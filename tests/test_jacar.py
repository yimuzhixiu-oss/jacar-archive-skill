"""离线单元测试：不访问外网，使用 tempfile + mock 覆盖命名、解析、下载与 CLI 流程。"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import requests  # noqa: E402
from PIL import Image  # noqa: E402

import client as client_mod  # noqa: E402
import fetcher as fetcher_mod  # noqa: E402
import jacar  # noqa: E402
import locator  # noqa: E402
import naming  # noqa: E402
import parser as parser_mod  # noqa: E402
import pack as pack_mod  # noqa: E402


# ── 测试通用替身 ─────────────────────────────────────────
class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None, text=None, chunks=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self._text = text
        self._chunks = chunks
        self.closed = False
        self.close_calls = 0

    @property
    def text(self):
        if self._text is not None:
            return self._text
        return self.content.decode("utf-8", errors="replace")

    def iter_content(self, chunk_size=65536):
        if self._chunks is not None:
            for block in self._chunks:
                yield block
            return
        if self.content:
            yield self.content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def close(self):
        self.closed = True
        self.close_calls += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeWebClient:
    """jacar/fetcher 流程测试用的轻量 HTTP 客户端。"""

    def __init__(self, text_map=None, get_func=None, post_func=None, download_data=b""):
        self.text_map = text_map or {}
        self.get_func = get_func
        self.post_func = post_func
        self.download_data = download_data
        self.text_calls = []
        self.get_calls = []
        self.post_calls = []
        self.download_calls = []

    def text(self, url, **kwargs):
        self.text_calls.append(url)
        if callable(self.text_map):
            return self.text_map(url)
        if url in self.text_map:
            return self.text_map[url]
        for key, value in self.text_map.items():
            if key in url:
                return value
        return ""

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if self.get_func:
            return self.get_func(url, **kwargs)
        return FakeResponse(200, content=b"", headers={"Content-Type": "text/csv"})

    def post(self, url, data=None, **kwargs):
        self.post_calls.append((url, data, kwargs))
        if self.post_func:
            return self.post_func(url, data)
        if url.endswith("/aj/ajax/search/csv"):
            return FakeResponse(200, text="[]")
        return FakeResponse(200, content=b"a,b\n1,2\n", headers={"Content-Type": "text/csv"})

    def download(self, url, dest, **kwargs):
        self.download_calls.append((url, dest, kwargs))
        Path(dest).write_bytes(self.download_data)
        return len(self.download_data)


VALID_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n"


def _jpeg_bytes(color="red", fmt="JPEG", size=(12, 12)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


def _meta_html(ref: str, title: str = "测试件") -> str:
    return (
        "<html><body><dl>"
        f"<dt>件名標題</dt><dd>{title}</dd>"
        f"<dt>レファレンスコード</dt><dd>{ref}</dd>"
        "<dt>内容</dt><dd>内容文本</dd>"
        "</dl></body></html>"
    )


def _viewer_html(items: list[dict]) -> str:
    payload = json.dumps(items, ensure_ascii=False)
    return f"<html><script>var najContentList = {payload};</script></html>"


def _pdf_entry(name="官方.pdf", path="/content/item/da12/c/raw/doc.pdf") -> list[dict]:
    return [{
        "id": "1",
        "contentName": name,
        "type": "pdf",
        "path": path,
        "format": "application/pdf",
        "size": "10",
    }]


def _canvas_entry(path="/content/item/da12/c/iiif/p1.jp2") -> list[dict]:
    return [{
        "id": "1",
        "contentName": "p1",
        "type": "iiifcanvas",
        "path": path,
        "format": "image/jp2",
    }]


def _record(refcode, title, kind="件名", hierarchy=None, viewer_url=None, csv_id=""):
    return parser_mod.Record(
        refcode=refcode,
        kind=kind,
        title=title,
        hierarchy=list(hierarchy or []),
        summary={"規模": "1"},
        csv_id=csv_id,
        viewer_url=viewer_url,
    )


def _fake_export(client, fond, dest, *, fallback_ids=None):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("a,b\n1,2\n", encoding="utf-8")
    return 1


def _make_plan_item(
    ref, title, d, *, dir_name=None, pdf_name=None, viewer_url=None, flat=False
):
    dir_name = dir_name or title
    pdf_name = pdf_name or f"{title}.pdf"
    return {
        "refcode": ref,
        "title": title,
        "dir_name": dir_name,
        "dir": str(d),
        "flat": flat,
        "viewer_url": viewer_url,
        "pdf_name": pdf_name,
        "pdf": str(Path(d) / pdf_name),
        "pages": "1",
        "content_chars": 0,
        "skip": False,
    }


def _make_plan(base, book_dir, fond, items, *, meta_only=False, meta_name="目錄.md"):
    return {
        "created_at": "2025-01-01T00:00:00+00:00",
        "schema": 3,
        "locate": None,
        "meta_only": meta_only,
        "only_item": False,
        "base": str(base),
        "source_url": f"https://www.jacar.archives.go.jp/aj/search?fond={fond}",
        "fond": fond,
        "book_title": "测试簿冊",
        "book_dir": str(book_dir),
        "book_dir_notes": [],
        "notes": [],
        "total": len(items) + 1,
        "csv_path": str(Path(book_dir) / "選擇材料.csv"),
        "csv_name": "選擇材料.csv",
        "csv_rows": len(items) + 1,
        "csv_ids": [],
        "meta_name": meta_name,
        "existing_items": 0,
        "already_done": 0,
        "warnings": [],
        "items": items,
    }


def _write_plan(plan: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ── 1. naming ────────────────────────────────────────────
class NamingTests(unittest.TestCase):
    def test_three_digit_prefix(self):
        self.assertEqual(naming.derive_numbering("100 大正９年"), ("100.", "大正９年"))
        self.assertEqual(naming.derive_numbering("１００ 大正９年"), ("100.", "大正９年"))
        self.assertEqual(
            naming.derive_numbering("2.１９１７年〔大正６年〕"),
            ("2.", "１９１７年〔大正６年〕"),
        )
        self.assertEqual(naming.derive_numbering("1.6.1西比利亜"), ("1.6.1", "西比利亜"))

    def test_date_prefix_is_not_numbered(self):
        for title in ("７年５月１日事件", "１０月１日報告書"):
            self.assertIsNone(naming.PREFIX.match(title))
            self.assertEqual(naming.derive_numbering(title, zero_prefix=False), ("", title))

    def test_tail_rule_two_digits(self):
        self.assertEqual(
            naming.derive_numbering("１ 露国政変概要 １２", tail_rule=True),
            ("1.12", "露国政変概要 12"),
        )
        self.assertEqual(
            naming.derive_numbering("１ 露国政変概要 １", tail_rule=True),
            ("1.1", "露国政変概要 1"),
        )

    def test_single_segment_book_dir_does_not_nest(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "某簿冊"
            base.mkdir()
            got, notes = naming.resolve_book_dir(base, "某簿冊")
            self.assertEqual(got, base)
            self.assertTrue(any("直接使用 base" in n for n in notes))

    def test_multi_segment_book_dir_skips_matching_first(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "某簿冊"
            base.mkdir()
            got, notes = naming.resolve_book_dir(base, "某簿冊／第一巻")
            self.assertEqual(got, base / "第一巻")
            self.assertTrue(any("已跳过" in n for n in notes))

    def test_resolve_path_sanitizes_and_truncates_segments(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            got, _ = naming.resolve_path(
                base, ["a:b", "长" * 100, "   "], dry=True, max_name_bytes=20
            )
            parts = got.relative_to(base).parts
            self.assertEqual(len(parts), 2)
            self.assertNotIn(":", parts[0])
            self.assertLessEqual(len(parts[1].encode("utf-8")), 20)
            self.assertTrue(parts[1].endswith("…"))

    def test_fit_name_tiny_limits(self):
        self.assertEqual(naming.fit_name("abc", 0), ("", True))
        self.assertEqual(naming.fit_name("abc", -3), ("", True))
        for limit in (1, 2, 3):
            out, truncated = naming.fit_name("abcdef", limit)
            self.assertTrue(truncated)
            self.assertLessEqual(len(out.encode("utf-8")), limit)
        out, truncated = naming.fit_name("中文测试", 5)
        self.assertTrue(truncated)
        self.assertLessEqual(len(out.encode("utf-8")), 5)
        self.assertTrue(out.endswith("…"))
        self.assertEqual(naming.fit_name("abc", 10), ("abc", False))


# ── 2. locator ───────────────────────────────────────────
class LocatorTests(unittest.TestCase):
    def test_filter_by_hierarchy_does_not_scan_root_or_ancestors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "史料"
            c1 = root / "外務省外交史料館" / "3項" / "簿冊A"
            c2 = root / "防衛省防衛研究所" / "2項" / "簿冊A"
            c1.mkdir(parents=True)
            c2.mkdir(parents=True)
            got = locator._filter_by_hierarchy(
                [c1, c2], ["外務省外交史料館", "3項"], root
            )
            self.assertEqual(got, [c1])

    def test_filter_by_hierarchy_ignores_single_char_hints(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "史"
            c = root / "外務省外交史料館" / "簿冊"
            c.mkdir(parents=True)
            self.assertEqual(
                locator._filter_by_hierarchy([c], ["外務省外交史料館"], root), [c]
            )
            self.assertEqual(locator._filter_by_hierarchy([c], ["史"], root), [])

    def test_build_chain_respects_max_name_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            place = locator.build_chain(
                root, ["长" * 100, "簿冊"], max_name_bytes=15
            )
            self.assertEqual(place.book_dir.parent.parent, root)
            self.assertLessEqual(
                len(place.book_dir.parent.name.encode("utf-8")), 15
            )
            self.assertFalse(place.created[0].exists())


# ── 3. parser ────────────────────────────────────────────
class ParserTests(unittest.TestCase):
    def test_parse_search_drift_with_broken_count_number(self):
        html = (
            '<div class="archive-result-header__count-total">'
            '<span class="count-number"></span></div>'
            '<div data-count="25"></div>'
        )
        with self.assertRaises(parser_mod.ParseDrift) as cm:
            parser_mod.parse_search(html)
        self.assertIn("25", str(cm.exception))

    def test_parse_search_normal_row_and_count(self):
        html = """
        <ul>
          <li class="archive-result-table__body-item">
            <span class="cmn-category-label__text">件名</span>
            <div class="result-header__title">测试标题</div>
            <div class="result-info__item">
              <dt>レファレンスコード</dt><dd>B03051171200</dd>
            </div>
          </li>
        </ul>
        <div class="archive-result-header__count-total">
          <span class="count-number" data-count="1">1</span>
        </div>
        """
        sp = parser_mod.parse_search(html)
        self.assertEqual(sp.total, 1)
        self.assertEqual(len(sp.records), 1)
        self.assertEqual(sp.records[0].refcode, "B03051171200")

    def test_parse_meta_citation_with_span_and_inner_quote(self):
        html = (
            "<html><body><p>"
            "「外務省「露国革命」一件」"
            "<span>JACAR(アジア歴史資料センター)</span>"
            "Ref.<span>B03051171200</span>"
            "</p></body></html>"
        )
        meta = parser_mod.parse_meta(html)
        self.assertIn("引用例", meta)
        self.assertIn("露国革命", meta["引用例"])
        self.assertIn("JACAR", meta["引用例"])
        self.assertIn("B03051171200", meta["引用例"])

    def test_parse_viewer_types_and_js_comments(self):
        js = """var najContentList = [
        // comment with ] and [
        {"id":"1","contentName":"a.pdf","type":"pdf","path":"/content/a.pdf","format":"application/pdf"},
        /* block ] [ */
        {"id":"2","contentName":"p","type":"","format":"image/jp2","path":"/content/item/da12/c/iiif/x.jp2"},
        {"id":"3","contentName":"q","type":"iiifcanvas","format":"image/jp2","path":"/content/item/da12/c/iiif/y.jp2"}
        ];"""
        entries = parser_mod.parse_viewer(js)
        self.assertEqual([e.kind for e in entries], ["pdf", "iiifcanvas", "iiifcanvas"])


# ── 4. client ────────────────────────────────────────────
class ClientTests(unittest.TestCase):
    def _client(self, responses, retries=1):
        c = client_mod.JacarClient(delay=0, retries=retries)
        c.session = FakeSession(responses)
        return c

    def test_download_416_resets_and_restarts(self):
        full = b"%PDF-1.4 hello %%EOF"
        r416 = FakeResponse(416)
        r200 = FakeResponse(
            200, content=full, headers={"Content-Length": str(len(full))}
        )
        c = self._client([r416, r200], retries=0)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.part"
            dest.write_bytes(b"partial")
            n = c.download("https://example/x", dest)
            self.assertEqual(n, len(full))
            self.assertEqual(dest.read_bytes(), full)
        self.assertTrue(r416.closed)
        self.assertTrue(r200.closed)
        self.assertIn("Range", c.session.calls[0][2]["headers"])
        self.assertNotIn("Range", c.session.calls[1][2]["headers"])

    def test_download_truncated_content_length_retries_with_range(self):
        data = b"abcdefghij"
        r1 = FakeResponse(
            200, content=b"abc", headers={"Content-Length": str(len(data))}
        )
        r2 = FakeResponse(
            206,
            content=b"defghij",
            headers={"Content-Length": "7", "Content-Range": "bytes 3-9/10"},
        )
        c = self._client([r1, r2], retries=1)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.part"
            n = c.download("https://example/x", dest)
            self.assertEqual(n, 10)
            self.assertEqual(dest.read_bytes(), data)
        self.assertEqual(len(c.session.calls), 2)
        self.assertEqual(c.session.calls[1][2]["headers"], {"Range": "bytes=3-"})
        self.assertTrue(r1.closed)
        self.assertTrue(r2.closed)

    def test_download_disconnect_mid_stream_retries(self):
        class Disconnect(FakeResponse):
            def iter_content(self, chunk_size=65536):
                yield b"abc"
                raise requests.ConnectionError("boom")

        r1 = Disconnect(200, headers={"Content-Length": "10"})
        r2 = FakeResponse(
            206,
            content=b"defghij",
            headers={"Content-Length": "7", "Content-Range": "bytes 3-9/10"},
        )
        c = self._client([r1, r2], retries=1)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.part"
            self.assertEqual(c.download("https://example/x", dest), 10)
            self.assertEqual(dest.read_bytes(), b"abcdefghij")

    def test_502_transient_retry_closes_previous_response(self):
        r502 = FakeResponse(502)
        r200 = FakeResponse(200, content=b"ok")
        c = self._client([r502, r200], retries=1)
        with mock.patch.object(client_mod.time, "sleep") as sleep:
            resp = c.get("https://example/x")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(r502.closed)
        sleep.assert_called_once_with(1)

    def test_5xx_exhausted_returns_last_response(self):
        r1 = FakeResponse(500)
        r2 = FakeResponse(504)
        c = self._client([r1, r2], retries=1)
        with mock.patch.object(client_mod.time, "sleep"):
            resp = c.get("https://example/x")
        self.assertEqual(resp.status_code, 504)
        self.assertTrue(r1.closed)
        self.assertFalse(r2.closed)

    def test_429_retry_closes_and_backs_off(self):
        r1 = FakeResponse(429)
        r2 = FakeResponse(200, content=b"ok")
        c = self._client([r1, r2], retries=1)
        with mock.patch.object(client_mod.time, "sleep") as sleep:
            resp = c.get("https://example/x")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(r1.closed)
        sleep.assert_called_once_with(30)

    def test_download_closes_stream_response(self):
        data = b"hello world"
        r = FakeResponse(
            200, content=data, headers={"Content-Length": str(len(data))}
        )
        c = self._client([r], retries=0)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "f.bin"
            self.assertEqual(c.download("https://example/x", dest), len(data))
            self.assertEqual(dest.read_bytes(), data)
        self.assertTrue(r.closed)

    def test_download_does_not_retry_http_404(self):
        r404 = FakeResponse(404)
        c = self._client([r404, FakeResponse(200)], retries=2)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.part"
            with self.assertRaises(requests.HTTPError):
                c.download("https://example/x", dest)
            self.assertFalse(dest.exists())
        self.assertEqual(len(c.session.calls), 1)
        self.assertTrue(r404.closed)

    def test_download_does_not_double_retry_get_failure(self):
        retries = 2
        c = self._client(
            [requests.ConnectionError("boom") for _ in range((retries + 1) ** 2)],
            retries=retries,
        )
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.part"
            with mock.patch.object(client_mod.time, "sleep"):
                with self.assertRaises(requests.ConnectionError):
                    c.download("https://example/x", dest)
        self.assertEqual(len(c.session.calls), retries + 1)


# ── 5. fetcher ───────────────────────────────────────────
class FetcherTests(unittest.TestCase):
    def test_export_csv_does_not_swallow_ratelimited(self):
        cl = mock.Mock()
        cl.get.return_value = FakeResponse(200)
        cl.post.side_effect = client_mod.RateLimited("limit")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(client_mod.RateLimited):
                fetcher_mod.export_csv(cl, "B03051171200", Path(td) / "a.csv")

    def test_export_csv_first_get_raises_for_status(self):
        cl = mock.Mock()
        cl.get.return_value = FakeResponse(404)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(requests.HTTPError):
                fetcher_mod.export_csv(cl, "B03051171200", Path(td) / "a.csv")

    def test_export_csv_uses_fallback_ids_and_atomic_write(self):
        cl = mock.Mock()
        cl.get.return_value = FakeResponse(200)
        calls = []

        def post(url, data=None, **kwargs):
            calls.append((url, data))
            if url.endswith("/aj/ajax/search/csv"):
                return FakeResponse(200, text="{}")
            return FakeResponse(
                200,
                content=b"a,b\n1,2\n",
                headers={"Content-Type": "text/csv"},
            )

        cl.post.side_effect = post
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "list.csv"
            rows = fetcher_mod.export_csv(
                cl, "B03051171200", dest,
                fallback_ids=["aj11/A", "", "aj11/B"],
            )
            self.assertEqual(rows, 1)
            self.assertEqual(calls[1][1]["ids"], "aj11/A,aj11/B")
            self.assertEqual(dest.read_bytes(), b"a,b\n1,2\n")
            self.assertFalse(dest.with_suffix(".csv.tmp").exists())

    def test_export_csv_rejects_html_error_page(self):
        for headers, body in (
            ({"Content-Type": "text/html; charset=utf-8"}, b"<html>err</html>"),
            ({"Content-Type": "text/csv"}, b"<!DOCTYPE html><html>err</html>"),
        ):
            cl = mock.Mock()
            cl.get.return_value = FakeResponse(200)

            def post(url, data=None, _headers=headers, _body=body, **kwargs):
                if url.endswith("/aj/ajax/search/csv"):
                    return FakeResponse(200, text="[]")
                return FakeResponse(200, content=_body, headers=_headers)

            cl.post.side_effect = post
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "list.csv"
                with self.assertRaises(RuntimeError):
                    fetcher_mod.export_csv(cl, "B03051171200", dest)
                self.assertFalse(dest.exists())

    def test_fetch_pdf_rejects_missing_eof(self):
        class DownloadClient:
            def __init__(self, data):
                self.data = data
                self.calls = []

            def download(self, url, dest, **kwargs):
                self.calls.append((url, dest))
                Path(dest).write_bytes(self.data)
                return len(self.data)

        entry = parser_mod.ViewerEntry("1", "x.pdf", "pdf", "/content/x.pdf")
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td)
            bad = DownloadClient(b"%PDF-1.4\nno eof marker")
            with self.assertRaises(RuntimeError):
                fetcher_mod.fetch_pdf(
                    bad, entry, dest_dir, refcode="B03051171200", key="B03051171200"
                )
            self.assertFalse((dest_dir / "x.pdf").exists())
            self.assertFalse(list(dest_dir.glob(".*.part")))

            good = DownloadClient(VALID_PDF)
            path, official, size, new = fetcher_mod.fetch_pdf(
                good, entry, dest_dir, refcode="B03051171200", key="B03051171200"
            )
            self.assertEqual(path, dest_dir / "x.pdf")
            self.assertTrue(new)
            self.assertEqual(path.read_bytes(), VALID_PDF)

    def test_fetch_canvas_pdf_key_cache_rejects_non_image_and_keeps_atomic(self):
        good = _jpeg_bytes("red")

        class ImgClient:
            def __init__(self):
                self.urls = []

            def get(self, url, **kwargs):
                self.urls.append(url)
                if len(self.urls) == 1:
                    return FakeResponse(200, content=good)
                return FakeResponse(200, content=b"<html>not an image</html>")

        entries = [
            parser_mod.ViewerEntry(
                "1", "p1", "iiifcanvas", "/content/da12/x/iiif/p1.jp2"
            ),
            parser_mod.ViewerEntry(
                "2", "p2", "iiifcanvas", "/content/da12/x/iiif/p2.jp2"
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td)
            with self.assertRaises(RuntimeError):
                fetcher_mod.fetch_canvas_pdf(
                    ImgClient(), entries, dest_dir,
                    origin="https://example", official="out.pdf", key="B:1",
                )
            cache = dest_dir / ".B_1.pages"
            self.assertTrue((cache / "0001.jpg").is_file())
            self.assertEqual((cache / "0001.jpg").read_bytes(), good)
            self.assertFalse((cache / "0001.jpg.tmp").exists())
            self.assertFalse((cache / "0002.jpg").exists())
            self.assertFalse((cache / "0002.jpg.tmp").exists())
            self.assertFalse((dest_dir / "out.pdf").exists())

    def test_fetch_canvas_pdf_atomic_page_and_allow_existing_false(self):
        good = _jpeg_bytes("blue")
        entries = [
            parser_mod.ViewerEntry(
                "1", "p1", "iiifcanvas", "/content/da12/x/iiif/p1.jp2"
            )
        ]

        class ImgClient:
            def __init__(self):
                self.urls = []

            def get(self, url, **kwargs):
                self.urls.append(url)
                return FakeResponse(200, content=good)

        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td)
            replace_calls = []
            orig_replace = fetcher_mod.os.replace

            def spy_replace(src, dst):
                replace_calls.append((Path(src), Path(dst)))
                return orig_replace(src, dst)

            with mock.patch.object(fetcher_mod.os, "replace", side_effect=spy_replace):
                result = fetcher_mod.fetch_canvas_pdf(
                    ImgClient(), entries, dest_dir,
                    origin="https://example", official="out.pdf", key="ref",
                )
            self.assertEqual(result[0], dest_dir / "out.pdf")
            self.assertTrue(result[0].read_bytes().startswith(b"%PDF"))
            self.assertTrue(
                any(
                    s.name.endswith(".jpg.tmp") and d.name.endswith(".jpg")
                    for s, d in replace_calls
                )
            )
            self.assertFalse((dest_dir / ".ref.pages").exists())

            # allow_existing=False：不覆盖已有冲突文件，写到临时 assembled
            existing = dest_dir / "keep.pdf"
            existing.write_bytes(b"OLD-CONTENT")
            c = ImgClient()
            got, _official, size, new = fetcher_mod.fetch_canvas_pdf(
                c, entries, dest_dir,
                origin="https://example", official="keep.pdf", key="ref",
                allow_existing=False,
            )
            self.assertEqual(got, dest_dir / ".ref.assembled.pdf")
            self.assertTrue(new)
            self.assertEqual(existing.read_bytes(), b"OLD-CONTENT")
            self.assertEqual(size, got.stat().st_size)
            self.assertTrue(got.read_bytes().startswith(b"%PDF"))

            # allow_existing=True：已有成品直接复用，不发请求
            c2 = ImgClient()
            got2, _official2, _size2, new2 = fetcher_mod.fetch_canvas_pdf(
                c2, entries, dest_dir,
                origin="https://example", official="keep.pdf", key="ref",
            )
            self.assertEqual(got2, existing)
            self.assertFalse(new2)
            self.assertEqual(c2.urls, [])

    def test_write_meta_md_detailed_auto_skip_same_and_refuse_other(self):
        html = (
            "<html><body><dl>"
            "<dt>件名標題</dt><dd>测试标</dd>"
            "<dt>レファレンスコード</dt><dd>B03051171200</dd>"
            "<dt>階層</dt><dd>外務省／系列</dd>"
            "<dt>内容</dt><dd>内容文本</dd>"
            "</dl></body></html>"
        )

        class MetaClient:
            def text(self, url):
                return html

        class BoomClient:
            def text(self, url):
                raise AssertionError("同一条目已有著录，不应重新抓取")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            detail_path = d / "目錄詳細情報.md"
            chars = fetcher_mod.write_meta_md(
                MetaClient(), "B03051171200", detail_path
            )
            detail = detail_path.read_text(encoding="utf-8")
            self.assertGreater(chars, 0)
            self.assertIn("階層\n\n外務省／系列", detail)
            self.assertFalse(detail_path.with_suffix(".md.tmp").exists())

            normal_path = d / "目錄.md"
            fetcher_mod.write_meta_md(MetaClient(), "B03051171200", normal_path)
            normal = normal_path.read_text(encoding="utf-8")
            self.assertNotIn("階層", normal)

            self.assertEqual(
                fetcher_mod.write_meta_md(
                    BoomClient(), "B03051171200", detail_path
                ),
                0,
            )
            self.assertEqual(detail_path.read_text(encoding="utf-8"), detail)

            with self.assertRaises(RuntimeError):
                fetcher_mod.write_meta_md(
                    MetaClient(), "C02031334200", detail_path
                )
            self.assertEqual(detail_path.read_text(encoding="utf-8"), detail)

    def test_fetch_canvas_pdf_empty_entries_raises_value_error(self):
        class NoCallClient:
            def get(self, url, **kwargs):
                raise AssertionError("空列表不应发起请求")

        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td)
            with self.assertRaisesRegex(ValueError, "没有可合成的页面"):
                fetcher_mod.fetch_canvas_pdf(
                    NoCallClient(), [], dest_dir,
                    origin="https://example", official="out.pdf", key="ref",
                )
            self.assertEqual(list(dest_dir.iterdir()), [])


# ── 6a. jacar CLI 与 plan 细节 ───────────────────────────
class JacarCliTests(unittest.TestCase):
    def _run(self, argv, **patches):
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(jacar, name, value))
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            stack.enter_context(contextlib.redirect_stdout(out))
            rc = jacar.main()
        return rc, out.getvalue()

    def test_common_options_before_and_after_subcommand_reach_make_client(self):
        for argv in (
            [
                "jacar.py", "--delay", "1.5", "--retries", "2",
                "--timeout", "9", "probe", "B03051171200",
            ],
            [
                "jacar.py", "probe", "B03051171200",
                "--delay", "1.5", "--retries", "2", "--timeout", "9",
            ],
        ):
            with mock.patch.object(jacar, "make_client") as mk, \
                    mock.patch.object(jacar, "fetch_all", return_value=([], 0)):
                self._run(argv)
            mk.assert_called_once_with(delay=1.5, retries=2, timeout=9)

    def test_cli_overrides_config_delay(self):
        with mock.patch.object(jacar, "make_client") as mk, \
                mock.patch.object(jacar, "load_config", return_value={"delay": 99.0}), \
                mock.patch.object(jacar, "fetch_all", return_value=([], 0)):
            self._run(["jacar.py", "probe", "B03051171200"])
        mk.assert_called_once_with(delay=99.0, retries=3, timeout=60)

        with mock.patch.object(jacar, "make_client") as mk, \
                mock.patch.object(jacar, "load_config", return_value={"delay": 99.0}), \
                mock.patch.object(jacar, "fetch_all", return_value=([], 0)):
            self._run(["jacar.py", "probe", "B03051171200", "--delay", "2"])
        mk.assert_called_once_with(delay=2.0, retries=3, timeout=60)

    def test_parse_drift_main_exits_5_without_traceback(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(jacar, "make_client"), \
                mock.patch.object(
                    jacar, "fetch_all",
                    side_effect=parser_mod.ParseDrift("页面结构变化"),
                ), \
                mock.patch.object(
                    sys, "argv", ["jacar.py", "probe", "B03051171200"]
                ), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = jacar.main()
        self.assertEqual(rc, 5)
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())
        self.assertIn("解析失败", out.getvalue())

    def test_plan_numbering_raw_accepted_and_applied(self):
        with tempfile.TemporaryDirectory() as td:
            base = (Path(td) / "base").resolve()
            base.mkdir()
            book = _record("B99999999999", "测试簿冊", kind="簿冊")
            item = _record("B99999999998", "1.主项／１）子项")
            records = [book, item]
            common_patches = {
                "load_config": mock.Mock(return_value={}),
                "make_client": mock.Mock(),
                "fetch_all": mock.Mock(return_value=(records, 2)),
            }
            with contextlib.ExitStack() as stack:
                for name, value in common_patches.items():
                    stack.enter_context(mock.patch.object(jacar, name, value))
                stack.enter_context(mock.patch.object(sys, "argv", [
                    "jacar.py", "plan",
                    "https://www.jacar.archives.go.jp/aj/search?fond=B99999999999",
                    "--base", str(base), "--numbering", "raw",
                ]))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                rc = jacar.main()
            self.assertEqual(rc, 0)
            plan_file = base / ".jacar" / "plan-B99999999999.json"
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            self.assertEqual(plan["items"][0]["dir_name"], "1.主项／１）子项")

    def test_plan_layers_full_creates_no_dirs_and_writes_under_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = (Path(td) / "root").resolve()
            root.mkdir()
            hier = [
                parser_mod.HierNode("外務省外交史料館", "CA0000000000", "node"),
                parser_mod.HierNode("系列", "CA0000000001", "node"),
                parser_mod.HierNode("3項", "CA0000000002", "node"),
            ]
            book = _record(
                "B99999999999", "主题／第一巻", kind="簿冊", hierarchy=hier
            )
            with mock.patch.object(jacar, "load_config", return_value={}), \
                    mock.patch.object(jacar, "make_client"), \
                    mock.patch.object(
                        jacar, "fetch_all", return_value=([book], 1)
                    ), \
                    mock.patch.object(sys, "argv", [
                        "jacar.py", "plan",
                        "https://www.jacar.archives.go.jp/aj/search?fond=B99999999999",
                        "--root", str(root), "--layers", "full",
                    ]), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = jacar.main()
            self.assertEqual(rc, 0)
            plan_file = root / ".jacar" / "plan-B99999999999.json"
            self.assertTrue(plan_file.is_file())
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            expected_base = (
                root / "外務省外交史料館" / "系列" / "3項" / "主题"
            )
            self.assertEqual(Path(plan["base"]), expected_base)
            self.assertEqual(
                Path(plan["book_dir"]), expected_base / "第一巻"
            )
            self.assertFalse(expected_base.exists())
            self.assertFalse((root / "外務省外交史料館").exists())
            self.assertEqual([p.name for p in root.iterdir()], [".jacar"])

    def test_plan_layers_full_respects_explicit_book_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = (Path(td) / "root").resolve()
            root.mkdir()
            custom = root / "自定义簿冊"
            book = _record(
                "B99999999999", "主题／第一巻", kind="簿冊",
                hierarchy=[parser_mod.HierNode("外務省外交史料館")],
            )
            with mock.patch.object(jacar, "load_config", return_value={}), \
                    mock.patch.object(jacar, "make_client"), \
                    mock.patch.object(
                        jacar, "fetch_all", return_value=([book], 1)
                    ), \
                    mock.patch.object(sys, "argv", [
                        "jacar.py", "plan",
                        "https://www.jacar.archives.go.jp/aj/search?fond=B99999999999",
                        "--root", str(root), "--layers", "full",
                        "--book-dir", str(custom),
                    ]), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = jacar.main()
            self.assertEqual(rc, 0)
            plan = json.loads(
                (root / ".jacar" / "plan-B99999999999.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(Path(plan["book_dir"]), custom)
            self.assertEqual(Path(plan["base"]), root)
            self.assertFalse(custom.exists())

    def test_plan_auto_locate_single_segment_uses_parent_as_base(self):
        with tempfile.TemporaryDirectory() as td:
            root = (Path(td) / "root").resolve()
            item_dir = root / "簿冊名"
            item_dir.mkdir(parents=True)
            book = _record("B99999999999", "簿冊名", kind="簿冊")
            with mock.patch.object(jacar, "load_config", return_value={}), \
                    mock.patch.object(jacar, "make_client"), \
                    mock.patch.object(
                        jacar, "fetch_all", return_value=([book], 1)
                    ), \
                    mock.patch.object(sys, "argv", [
                        "jacar.py", "plan",
                        "https://www.jacar.archives.go.jp/aj/search?fond=B99999999999",
                        "--root", str(root),
                    ]), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = jacar.main()
            self.assertEqual(rc, 0)
            plan = json.loads(
                (root / ".jacar" / "plan-B99999999999.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(Path(plan["book_dir"]), item_dir)
            self.assertEqual(Path(plan["base"]), root)
            self.assertEqual(Path(plan["locate"]["base"]), root)

    def test_parse_target_case_insensitive_and_config_boolean(self):
        self.assertEqual(jacar.parse_target("b03051171200").value, "B03051171200")
        self.assertEqual(
            jacar.parse_target("/das/meta/b03051171200").value, "B03051171200"
        )
        with self.assertRaises(SystemExit) as cm:
            jacar.parse_target("not-a-target")
        self.assertIn("12 位资料编号", str(cm.exception))

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / ".jacar"
            cfg_path = cfg_dir / "config.json"
            with mock.patch.object(jacar, "CONFIG_DIR", cfg_dir), \
                    mock.patch.object(jacar, "CONFIG_PATH", cfg_path), \
                    mock.patch.object(sys, "argv", [
                        "jacar.py", "config", "--no-oldstyle-item-names",
                    ]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(jacar.main(), 0)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIs(cfg["oldstyle_item_names"], False)
            with mock.patch.object(jacar, "CONFIG_DIR", cfg_dir), \
                    mock.patch.object(jacar, "CONFIG_PATH", cfg_path), \
                    mock.patch.object(sys, "argv", [
                        "jacar.py", "config", "--oldstyle-item-names",
                    ]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(jacar.main(), 0)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIs(cfg["oldstyle_item_names"], True)

    def test_only_item_names_match_whole_book_plan(self):
        with tempfile.TemporaryDirectory() as td:
            base = (Path(td) / "base").resolve()
            base.mkdir()
            book = _record("B99999999990", "测试簿冊", kind="簿冊")
            parent = _record("B99999999991", "2.父项")
            child = _record("B99999999992", "2.1子项")
            noid1 = _record("B99999999993", "表紙")
            noid2 = _record("B99999999994", "表紙")
            records = [book, parent, child, noid1, noid2]

            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(jacar, "load_config", return_value={})
                )
                stack.enter_context(mock.patch.object(jacar, "make_client"))
                stack.enter_context(
                    mock.patch.object(
                        jacar, "fetch_all", return_value=(records, len(records))
                    )
                )
                stack.enter_context(
                    mock.patch.object(
                        sys, "argv",
                        [
                            "jacar.py", "plan",
                            "https://www.jacar.archives.go.jp/aj/search?fond=B99999999990",
                            "--base", str(base),
                        ],
                    )
                )
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                self.assertEqual(jacar.main(), 0)
                plan_file = base / ".jacar" / "plan-B99999999990.json"
                full_plan = json.loads(plan_file.read_text(encoding="utf-8"))
                full_names = {
                    it["refcode"]: it["dir_name"] for it in full_plan["items"]
                }
                self.assertEqual(full_names["B99999999991"], "2.0父项")
                self.assertEqual(full_names["B99999999992"], "2.1子项")
                self.assertEqual(full_names["B99999999993"], "0.表紙")
                self.assertEqual(full_names["B99999999994"], "0.表紙__2")

            hierarchy = [parser_mod.HierNode("测试簿冊", "B99999999990", "ref")]
            for ref in ("B99999999991", "B99999999993", "B99999999994"):
                with contextlib.ExitStack() as stack:
                    stack.enter_context(
                        mock.patch.object(jacar, "load_config", return_value={})
                    )
                    stack.enter_context(mock.patch.object(jacar, "make_client"))
                    stack.enter_context(
                        mock.patch.object(
                            jacar, "parse_hierarchy", return_value=hierarchy
                        )
                    )
                    stack.enter_context(
                        mock.patch.object(
                            jacar, "fetch_all",
                            return_value=(records, len(records)),
                        )
                    )
                    stack.enter_context(
                        mock.patch.object(
                            sys, "argv",
                            [
                                "jacar.py", "plan", f"/das/meta/{ref}",
                                "--base", str(base), "--only-item",
                            ],
                        )
                    )
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    self.assertEqual(jacar.main(), 0)
                    plan = json.loads(plan_file.read_text(encoding="utf-8"))
                    self.assertTrue(plan["only_item"])
                    self.assertEqual(len(plan["items"]), 1)
                    self.assertEqual(
                        plan["items"][0]["dir_name"], full_names[ref]
                    )


# ── 6b. jacar run / probe / locate / rename / verify ────
class JacarFlowTests(unittest.TestCase):
    def _run_func(self, func, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = func(args)
        return rc, out.getvalue()

    def test_run_rejects_non_schema_3(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            plan_file = _write_plan({"schema": 2, "items": []}, Path(td) / "plan.json")
            args = types.SimpleNamespace(
                plan=str(plan_file), confirm=True, delay=0, retries=0, timeout=1
            )
            with mock.patch.object(jacar, "make_client") as mk:
                rc, out = self._run_func(jacar.cmd_run, args)
            self.assertEqual(rc, 2)
            self.assertIn("schema", out)
            mk.assert_not_called()
            self.assertFalse(base.exists())

    def test_meta_only_then_normal_plan_run_downloads_pdf(self):
        with tempfile.TemporaryDirectory() as td:
            base = (Path(td) / "base").resolve()
            base.mkdir()
            book_ref, item_ref = "B99999999999", "B99999999998"
            book = _record(book_ref, "测试簿冊", kind="簿冊")
            item = _record(item_ref, "1.测试件")
            records = [book, item]

            def text_map(url):
                if "/das/meta/" in url:
                    ref = url.rsplit("/", 1)[-1]
                    return _meta_html(ref, "测试件")
                if "/das/image/" in url:
                    return _viewer_html(_pdf_entry())
                return ""

            fake = FakeWebClient(text_map=text_map, download_data=VALID_PDF)
            plan_file = base / ".jacar" / f"plan-{book_ref}.json"

            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(jacar, "load_config", return_value={})
                )
                stack.enter_context(
                    mock.patch.object(jacar, "make_client", return_value=fake)
                )
                stack.enter_context(
                    mock.patch.object(
                        jacar, "fetch_all", return_value=(records, len(records))
                    )
                )
                stack.enter_context(
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export)
                )
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

                # 1) --meta-only 出清单
                stack.enter_context(mock.patch.object(sys, "argv", [
                    "jacar.py", "plan", book_ref, "--base", str(base),
                    "--meta-only",
                ]))
                self.assertEqual(jacar.main(), 0)
                plan1 = json.loads(plan_file.read_text(encoding="utf-8"))
                self.assertTrue(plan1["meta_only"])
                self.assertFalse(plan1["items"][0]["skip"])

                # 2) --meta-only 执行：只写目錄.md
                stack.enter_context(mock.patch.object(sys, "argv", [
                    "jacar.py", "run", "--plan", str(plan_file), "--confirm",
                ]))
                self.assertEqual(jacar.main(), 0)
                d = Path(plan1["items"][0]["dir"])
                meta_path = d / "目錄.md"
                self.assertTrue(meta_path.is_file())
                meta_before = meta_path.read_text(encoding="utf-8")
                self.assertFalse(Path(plan1["items"][0]["pdf"]).exists())
                self.assertEqual(len(fake.download_calls), 0)

            # 3) 正常 plan 不应把仅有目錄.md 的条目判为已完成
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(jacar, "load_config", return_value={})
                )
                stack.enter_context(
                    mock.patch.object(jacar, "make_client", return_value=fake)
                )
                stack.enter_context(
                    mock.patch.object(
                        jacar, "fetch_all", return_value=(records, len(records))
                    )
                )
                stack.enter_context(
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export)
                )
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(mock.patch.object(sys, "argv", [
                    "jacar.py", "plan", book_ref, "--base", str(base),
                ]))
                self.assertEqual(jacar.main(), 0)
                plan2 = json.loads(plan_file.read_text(encoding="utf-8"))
                self.assertFalse(plan2["meta_only"])
                self.assertFalse(plan2["items"][0]["skip"])

            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(jacar, "make_client", return_value=fake)
                )
                stack.enter_context(
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export)
                )
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(mock.patch.object(sys, "argv", [
                    "jacar.py", "run", "--plan", str(plan_file), "--confirm",
                ]))
                self.assertEqual(jacar.main(), 0)
            self.assertEqual(len(fake.download_calls), 1)
            pdf_path = Path(plan2["items"][0]["pdf"])
            self.assertTrue(pdf_path.is_file())
            self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))
            self.assertEqual(meta_path.read_text(encoding="utf-8"), meta_before)

    def test_run_restores_seen_content_across_runs(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            base = tmp / "base"
            book_dir = base / "测试簿冊"
            old_dir = book_dir / "旧条目"
            old_dir.mkdir(parents=True)
            old_pdf = old_dir / "same.pdf"
            old_pdf.write_bytes(VALID_PDF)
            sig = "pdf:/content/item/same.pdf"
            manifest = {
                "schema": 1,
                "books": {},
                "items": {},
                "content_sigs": {sig: str(old_pdf)},
            }
            (base / ".jacar").mkdir(parents=True)
            (base / ".jacar" / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )

            ref = "B11111111111"
            d = book_dir / "新条目"
            item = _make_plan_item(ref, "新条目", d)
            plan = _make_plan(base, book_dir, "B99999999999", [item])
            plan_file = _write_plan(plan, tmp / "plan.json")
            fake = FakeWebClient(
                text_map=lambda url: _viewer_html(
                    _pdf_entry(path="/content/item/same.pdf")
                )
            )
            args = types.SimpleNamespace(
                plan=str(plan_file), confirm=True, delay=0, retries=0, timeout=1
            )
            with mock.patch.object(jacar, "make_client", return_value=fake), \
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export):
                rc, _ = self._run_func(jacar.cmd_run, args)
            self.assertEqual(rc, 0)
            mf = json.loads(
                (base / ".jacar" / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf["items"][ref]["state"], "dup")
            self.assertEqual(mf["items"][ref]["dup_of"], str(old_pdf))
            self.assertEqual(fake.download_calls, [])
            self.assertFalse(d.exists())

    def test_run_iiif_segments_same_cid_are_not_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            base = tmp / "base"
            book_dir = base / "测试簿冊"
            r1, r2 = "B11111111111", "B22222222222"
            d1, d2 = book_dir / "第一条", book_dir / "第二条"
            items = [
                _make_plan_item(r1, "第一条", d1),
                _make_plan_item(r2, "第二条", d2),
            ]
            plan = _make_plan(base, book_dir, "B99999999999", items)
            plan_file = _write_plan(plan, tmp / "plan.json")
            good = _jpeg_bytes("green")

            def text_map(url):
                if r1 in url:
                    return _viewer_html(_canvas_entry(
                        "/content/item/da12/SAME/iiif/segA.jp2"
                    ))
                return _viewer_html(_canvas_entry(
                    "/content/item/da12/SAME/iiif/segB.jp2"
                ))

            fake = FakeWebClient(
                text_map=text_map,
                get_func=lambda url, **kw: FakeResponse(200, content=good),
            )
            args = types.SimpleNamespace(
                plan=str(plan_file), confirm=True, delay=0, retries=0, timeout=1
            )
            with mock.patch.object(jacar, "make_client", return_value=fake), \
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export):
                rc, _ = self._run_func(jacar.cmd_run, args)
            self.assertEqual(rc, 0)
            mf = json.loads(
                (base / ".jacar" / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf["items"][r1]["state"], "done")
            self.assertEqual(mf["items"][r2]["state"], "done")
            for d in (d1, d2):
                pdfs = list(d.glob("*.pdf"))
                self.assertEqual(len(pdfs), 1)
                self.assertTrue(pdfs[0].read_bytes().startswith(b"%PDF"))

    def test_run_same_name_different_content_uses_sha256_suffix(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            base = tmp / "base"
            book_dir = base / "测试簿冊"
            d = book_dir / "条目"
            d.mkdir(parents=True)
            target = d / "条目.pdf"
            target.write_bytes(b"OLD-CONTENT")

            ref = "B11111111111"
            item = _make_plan_item(ref, "条目", d, pdf_name="条目.pdf")
            plan = _make_plan(base, book_dir, "B99999999999", [item])
            plan_file = _write_plan(plan, tmp / "plan.json")
            good = _jpeg_bytes("yellow")
            fake = FakeWebClient(
                text_map=lambda url: _viewer_html(_canvas_entry()),
                get_func=lambda url, **kw: FakeResponse(200, content=good),
            )
            args = types.SimpleNamespace(
                plan=str(plan_file), confirm=True, delay=0, retries=0, timeout=1
            )
            with mock.patch.object(jacar, "make_client", return_value=fake), \
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export):
                rc, out = self._run_func(jacar.cmd_run, args)
            self.assertEqual(rc, 0)
            self.assertEqual(target.read_bytes(), b"OLD-CONTENT")
            alt = d / "条目 (2).pdf"
            self.assertTrue(alt.is_file())
            self.assertTrue(alt.read_bytes().startswith(b"%PDF"))
            self.assertEqual(fake.download_calls, [])
            self.assertFalse((d / f".{ref}.assembled.pdf").exists())
            mf = json.loads(
                (base / ".jacar" / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf["items"][ref]["state"], "done")
            self.assertEqual(mf["items"][ref]["pdf"], str(alt))

    def test_run_same_name_same_content_deletes_temp(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            base = tmp / "base"
            book_dir = base / "测试簿冊"
            d = book_dir / "条目"
            d.mkdir(parents=True)
            ref = "B11111111111"
            good = _jpeg_bytes("purple")
            entries = [
                parser_mod.ViewerEntry(
                    "1", "p1", "iiifcanvas", "/content/item/da12/c/iiif/p1.jp2"
                )
            ]

            class ImgClient:
                def get(self, url, **kw):
                    return FakeResponse(200, content=good)

            assembled, _o, _s, _n = fetcher_mod.fetch_canvas_pdf(
                ImgClient(), entries, d,
                origin="https://example", official="条目.pdf", key=ref,
                allow_existing=False,
            )
            target = d / "条目.pdf"
            target.write_bytes(assembled.read_bytes())
            assembled.unlink()

            item = _make_plan_item(ref, "条目", d, pdf_name="条目.pdf")
            plan = _make_plan(base, book_dir, "B99999999999", [item])
            plan_file = _write_plan(plan, tmp / "plan.json")
            fake = FakeWebClient(
                text_map=lambda url: _viewer_html(_canvas_entry()),
                get_func=lambda url, **kw: FakeResponse(200, content=good),
            )
            args = types.SimpleNamespace(
                plan=str(plan_file), confirm=True, delay=0, retries=0, timeout=1
            )
            with mock.patch.object(jacar, "make_client", return_value=fake), \
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export):
                rc, _ = self._run_func(jacar.cmd_run, args)
            self.assertEqual(rc, 0)
            self.assertFalse((d / "条目 (2).pdf").exists())
            self.assertFalse((d / f".{ref}.assembled.pdf").exists())
            self.assertTrue(target.is_file())

    def test_run_meta_failure_does_not_redownload_pdf_on_resume(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            base = tmp / "base"
            book_dir = base / "测试簿冊"
            ref = "B11111111111"
            d = book_dir / "条目"
            item = _make_plan_item(ref, "条目", d)
            plan = _make_plan(base, book_dir, "B99999999999", [item])
            plan_file = _write_plan(plan, tmp / "plan.json")
            fake = FakeWebClient(
                text_map=lambda url: _viewer_html(_pdf_entry()),
                download_data=VALID_PDF,
            )
            meta_calls = []

            def meta_side(client, refcode, dest, **kwargs):
                meta_calls.append((refcode, Path(dest)))
                if len(meta_calls) == 1:
                    raise RuntimeError("目錄写入失败")
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_text(
                    f"レファレンスコード\n\n{refcode}\n", encoding="utf-8"
                )
                return 10

            args = types.SimpleNamespace(
                plan=str(plan_file), confirm=True, delay=0, retries=0, timeout=1
            )
            with mock.patch.object(jacar, "make_client", return_value=fake), \
                    mock.patch.object(jacar, "export_csv", side_effect=_fake_export), \
                    mock.patch.object(jacar, "write_meta_md", side_effect=meta_side):
                rc1, _ = self._run_func(jacar.cmd_run, args)
                self.assertEqual(rc1, 1)
                self.assertEqual(len(fake.download_calls), 1)
                self.assertTrue(Path(item["pdf"]).is_file())
                mf1 = json.loads(
                    (base / ".jacar" / "manifest.json").read_text(encoding="utf-8")
                )
                self.assertEqual(mf1["items"][ref]["state"], "pdf_done")

                rc2, _ = self._run_func(jacar.cmd_run, args)
                self.assertEqual(rc2, 0)
                self.assertEqual(len(fake.download_calls), 1)
                self.assertEqual(len(meta_calls), 2)
                self.assertTrue((d / "目錄.md").is_file())
                mf2 = json.loads(
                    (base / ".jacar" / "manifest.json").read_text(encoding="utf-8")
                )
                self.assertEqual(mf2["items"][ref]["state"], "done")

    def test_probe_national_iiif_canvas_book_returns_0(self):
        with tempfile.TemporaryDirectory() as td:
            del td
            book = _record("B99999999999", "测试簿冊", kind="簿冊")
            first = _record("B11111111111", "无链接条目")
            second = _record(
                "B22222222222", "有链接条目",
                viewer_url="https://digital.archives.go.jp/img/123",
            )
            records = [book, first, second]
            img = _jpeg_bytes("orange")

            def text_map(url):
                if "/das/meta/" in url:
                    ref = url.rsplit("/", 1)[-1]
                    return _meta_html(ref, "有链接条目")
                if "digital.archives.go.jp" in url:
                    return _viewer_html(_canvas_entry(
                        "/content/item/da12/c/iiif/p1.jp2"
                    ))
                return ""

            fake = FakeWebClient(
                text_map=text_map,
                get_func=lambda url, **kw: FakeResponse(200, content=img),
            )
            args = types.SimpleNamespace(
                target="B99999999999", delay=0, retries=0, timeout=1
            )
            with mock.patch.object(
                jacar, "fetch_all", return_value=(records, len(records))
            ), mock.patch.object(jacar, "make_client", return_value=fake):
                rc, out = self._run_func(jacar.cmd_probe, args)
            self.assertEqual(rc, 0)
            self.assertIn("逐页影像", out)
            self.assertIn("IIIF 影像", out)
            self.assertIn("正常", out)
            self.assertTrue(any("/das/meta/B22222222222" in u for u in fake.text_calls))
            self.assertFalse(any("/das/meta/B11111111111" in u for u in fake.text_calls))
            self.assertTrue(fake.get_calls)
            self.assertTrue(
                fake.get_calls[0][0].endswith("/full/1600,/0/default.jpg")
            )
            self.assertTrue(
                fake.get_calls[0][0].startswith("https://digital.archives.go.jp/")
            )

    def test_probe_img_target_returns_2(self):
        args = types.SimpleNamespace(
            target="https://digital.archives.go.jp/img/123",
            delay=0, retries=0, timeout=1,
        )
        with mock.patch.object(jacar, "make_client") as mk:
            rc, out = self._run_func(jacar.cmd_probe, args)
        self.assertEqual(rc, 2)
        self.assertIn("probe", out)
        mk.assert_not_called()

    def test_probe_returns_1_on_failed_check(self):
        book = _record("B99999999999", "测试簿冊", kind="簿冊")
        item = _record("B11111111111", "测试条目")
        records = [book, item]

        def text_map(url):
            if "/das/meta/" in url:
                return "<html><body>没有元数据</body></html>"
            if "/das/image/" in url:
                return _viewer_html(_pdf_entry())
            return ""

        fake = FakeWebClient(
            text_map=text_map,
            get_func=lambda url, **kw: FakeResponse(
                206,
                content=b"%PDF-1.4",
                headers={"Accept-Ranges": "bytes"},
            ),
        )
        args = types.SimpleNamespace(
            target="B99999999999", delay=0, retries=0, timeout=1
        )
        with mock.patch.object(
            jacar, "fetch_all", return_value=(records, len(records))
        ), mock.patch.object(jacar, "make_client", return_value=fake):
            rc, out = self._run_func(jacar.cmd_probe, args)
        self.assertEqual(rc, 1)
        self.assertIn("失败", out)

    def test_locate_single_item_resolves_book(self):
        with tempfile.TemporaryDirectory() as td:
            root = (Path(td) / "root").resolve()
            book_dir = (
                root / "外務省外交史料館" / "系列" / "3項 歐羅巴、其他"
                / "露國革命一件"
            )
            book_dir.mkdir(parents=True)
            book_ref, item_ref = "B99999999999", "B33333333333"
            hier = [
                parser_mod.HierNode("外務省外交史料館", "CA0000000000", "node"),
                parser_mod.HierNode("系列", "CA0000000001", "node"),
                parser_mod.HierNode("3項 歐羅巴、其他", "CA0000000002", "node"),
            ]
            book = _record(book_ref, "露国革命一件", kind="簿冊", hierarchy=hier)
            meta_page = (
                '<ol class="detail-header__main-tree-list">'
                '<li><div class="detail-header__main-tree-item-label">'
                f'<a href="/das/meta/{book_ref}">露国革命一件</a>'
                "</div></li></ol>"
            )
            fake = FakeWebClient(text_map={f"/das/meta/{item_ref}": meta_page})
            args = types.SimpleNamespace(
                target=f"/das/meta/{item_ref}",
                root=str(root), delay=0, retries=0, timeout=1,
            )
            with mock.patch.object(jacar, "load_config", return_value={}), \
                    mock.patch.object(jacar, "make_client", return_value=fake), \
                    mock.patch.object(
                        jacar, "fetch_all", return_value=([book], 1)
                    ) as fa:
                rc, out = self._run_func(jacar.cmd_locate, args)
            self.assertEqual(rc, 0)
            self.assertEqual(fa.call_args[0][1], book_ref)
            self.assertIn("露國革命一件", out)

    def test_rename_pdfs_keeps_pdf_suffix_for_long_name(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "测试簿冊"
            entry = book / "条目"
            entry.mkdir(parents=True)
            long_title = "超长标题" + "长" * 120
            meta = (
                f"件名標題\n\n{long_title}\n\n"
                "レファレンスコード\n\nB03051171200\n"
            )
            (entry / "目錄.md").write_text(meta, encoding="utf-8")
            (entry / "old.pdf").write_bytes(VALID_PDF)
            args = types.SimpleNamespace(book=str(book), confirm=True)
            rc, _ = self._run_func(jacar.cmd_rename_pdfs, args)
            self.assertEqual(rc, 0)
            pdfs = list(entry.glob("*.pdf"))
            self.assertEqual(len(pdfs), 1)
            self.assertTrue(pdfs[0].name.endswith(".pdf"))
            self.assertLessEqual(len(pdfs[0].name.encode("utf-8")), 240)
            self.assertFalse((entry / "old.pdf").exists())

    def test_rename_pdfs_supports_flat_book_dir(self):
        with tempfile.TemporaryDirectory() as td:
            book = Path(td) / "测试簿冊"
            book.mkdir()
            meta = (
                "件名標題\n\n1.测试条目\n\n"
                "レファレンスコード\n\nB03051171200\n"
            )
            (book / "目錄.md").write_text(meta, encoding="utf-8")
            (book / "old.pdf").write_bytes(VALID_PDF)
            args = types.SimpleNamespace(book=str(book), confirm=True)
            rc, _ = self._run_func(jacar.cmd_rename_pdfs, args)
            self.assertEqual(rc, 0)
            self.assertFalse((book / "old.pdf").exists())
            self.assertTrue((book / "测试条目.pdf").is_file())

    def test_fetch_all_zero_results_no_drift_warning(self):
        html = (
            '<div class="archive-result-header__count-total">'
            '<span class="count-number" data-count="0">0</span></div>'
        )
        fake = FakeWebClient(text_map={"/aj/search": html})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            records, total = jacar.fetch_all(fake, "B99999999999")
        self.assertEqual(records, [])
        self.assertEqual(total, 0)
        self.assertEqual(len(fake.text_calls), 1)
        self.assertNotIn("没有解析到任何条目", out.getvalue())
        self.assertNotIn("⚠", out.getvalue())

    def test_verify_works_with_only_root_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = (Path(td) / "root").resolve()
            entry = root / "条目"
            entry.mkdir(parents=True)
            (entry / "目录詳細情報.md").write_text(
                "レファレンスコード\n\nB03051171200\n", encoding="utf-8"
            )
            (entry / "x.pdf").write_bytes(VALID_PDF)
            out = io.StringIO()
            with mock.patch.object(
                jacar, "load_config", return_value={"root": str(root)}
            ), mock.patch.object(sys, "argv", ["jacar.py", "verify"]), \
                    contextlib.redirect_stdout(out):
                rc = jacar.main()
            self.assertEqual(rc, 0)
            self.assertIn("检查结果", out.getvalue())
            self.assertIn("有 目錄.md", out.getvalue())


# ── 7. pack.py ───────────────────────────────────────────
class PackTests(unittest.TestCase):
    def test_pack_from_renamed_dir_uses_frontmatter_name_and_excludes_junk(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            dst = tmp / "jacar-archive-skill"
            shutil.copytree(
                ROOT,
                dst,
                ignore=shutil.ignore_patterns(
                    ".git", "__pycache__", ".jacar", "downloads", ".DS_Store", "*.pyc"
                ),
            )
            (dst / "existing.zip").write_bytes(b"zip")
            (dst / "notes.bak").write_text("bak", encoding="utf-8")
            (dst / "scripts" / "x.bak-20240101").write_text("bak", encoding="utf-8")
            out_dir = tmp / "out"
            out_dir.mkdir()

            proc = subprocess.run(
                [sys.executable, str(dst / "scripts" / "pack.py"), str(out_dir)],
                cwd=str(tmp),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            zip_path = out_dir / "jacar-archive-v2.0.1.zip"
            self.assertTrue(zip_path.is_file())
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
            self.assertTrue(names)
            self.assertTrue(all(n.startswith("jacar-archive/") for n in names))
            self.assertIn("jacar-archive/SKILL.md", names)
            self.assertFalse(any(n.startswith("jacar-archive-skill/") for n in names))
            self.assertFalse(
                any("/tests/" in n or n.startswith("tests/") for n in names)
            )
            self.assertFalse(any(n.lower().endswith(".zip") for n in names))
            self.assertFalse(any(".bak" in Path(n).name for n in names))


if __name__ == "__main__":
    unittest.main()
