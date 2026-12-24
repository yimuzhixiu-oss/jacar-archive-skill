"""下载与生成：CSV 三步导出、PDF 直链、目錄.md。"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

from client import BASE, JacarClient, header_value
from parser import REF_RE, ViewerEntry, parse_meta, parse_viewer

META_ORDER = [
    "件名標題", "レファレンスコード", "所蔵館における請求番号", "言語",
    "作成者名称", "資料作成年月日", "規模", "組織歴/履歴", "内容",
]


# ── CSV ────────────────────────────────────────────────
def export_csv(
    client: JacarClient,
    fond: str,
    dest: Path,
    *,
    fallback_ids: list[str] | None = None,
) -> int:
    """三步导出整册材料清单；返回数据行数（不含表头）。"""
    resp = client.get(f"{BASE}/aj/search?fond={fond}")
    resp.raise_for_status()

    ids: list[str] = []
    try:
        resp = client.post(f"{BASE}/aj/ajax/search/csv", data={"isall": "1", "idaction": ""})
        parsed = json.loads(resp.text)
        if isinstance(parsed, list):
            ids = [str(x) for x in parsed if str(x).strip()]
    except (json.JSONDecodeError, ValueError, requests.RequestException):
        ids = []

    if not ids:
        # 回退：优先用调用方从检索页收集到的 csv-export value
        ids = [str(x) for x in (fallback_ids or []) if str(x).strip()]
    if not ids:
        ids = [f"aj11/{fond}"]

    resp = client.post(f"{BASE}/aj/download", data={"ids": ",".join(ids)})
    resp.raise_for_status()
    body = resp.content
    ctype = (header_value(resp, "Content-Type") or "").lower()
    head = body[:1024].decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n").lower()
    if "text/html" in ctype or head.startswith("<html") or head.startswith("<!doctype"):
        raise RuntimeError("导出 CSV 失败：服务器返回了 HTML 错误页")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(body)          # 原字节落盘，保留 BOM 与引号风格
    os.replace(tmp, dest)

    try:
        text = body.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        return max(0, len(rows) - 1)
    except UnicodeDecodeError:
        return 0


# ── PDF ────────────────────────────────────────────────
def viewer_target(refcode: str, viewer_url: str | None = None) -> str:
    """取件地址：优先用记录自带的「閲覧」链接，剥掉 #锚点。

    外務省/防衛省指向 /das/image/{ref}，国立指向 digital.archives.go.jp/img/{id}，
    两种页面里都有同一份 najContentList，所以这里只负责给出地址。
    """
    u = (viewer_url or "").strip()
    if u:
        u = u.split("#", 1)[0]
        return urljoin(BASE, u) if u.startswith("/") else u
    return f"{BASE}/das/image/{refcode}"


def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}" if p.scheme else BASE


def absolutize(viewer_url: str, path: str) -> str:
    """把 najContentList 里的相对 path 拼到该取件页所在的域名下。"""
    if path.startswith("http"):
        return path
    return urljoin(origin_of(viewer_url), path)


def resolve_viewer_entries(
    client: JacarClient,
    refcode: str,
    viewer_url: str | None = None,
) -> tuple[list[ViewerEntry], list[ViewerEntry]]:
    """取该条可下载内容，返回 (pdfs, canvases)。

    国立有些记录（如「表紙・目次」）只提供逐页图（`iiifcanvas` / .jp2），
    没有整本 PDF；上层据此走 IIIF 逐页合成。
    """
    html = client.text(viewer_target(refcode, viewer_url))
    entries = parse_viewer(html)
    pdfs = [e for e in entries if e.kind == "pdf" and e.path]
    canvases = [e for e in entries if e.kind in ("iiifcanvas", "image") and e.path]
    return pdfs, canvases


def resolve_pdf_entry(
    client: JacarClient,
    refcode: str,
    viewer_url: str | None = None,
) -> list[ViewerEntry]:
    """兼容旧调用：只返回 PDF 内容项。"""
    pdfs, _ = resolve_viewer_entries(client, refcode, viewer_url)
    return pdfs


def fetch_pdf(
    client: JacarClient,
    entry: ViewerEntry,
    dest_dir: Path,
    *,
    viewer_url: str = "",
    refcode: str = "",
    display_name: str | None = None,
    key: str = "",
) -> tuple[Path, str, int, bool]:
    """把已解析出的内容项落盘。返回 (路径, 官方名, 字节数, 是否新下载)。

    官方名相同时不重复写：国立不同 refcode 可能指向同一个整本 PDF，
    这时第二次只会命中已有文件。
    """
    target = viewer_target(refcode, viewer_url)
    url = entry.path if entry.path.startswith("http") else urljoin(origin_of(target), entry.path)
    official = display_name or entry.name or f"{refcode or key}.pdf"
    final = dest_dir / official

    if final.is_file() and final.stat().st_size > 0:
        return final, official, final.stat().st_size, False

    stem = (key or refcode).replace(":", "_")
    tmp = dest_dir / f".{stem}.part"
    size = client.download(url, tmp)

    with open(tmp, "rb") as fh:
        head = fh.read(5)
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        fh.seek(max(0, file_size - 2048))
        tail = fh.read(2048)
    if head[:4] != b"%PDF":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"下载到的不是 PDF（前 5 字节 {head!r}）")
    if b"%%EOF" not in tail:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"下载到的 PDF 不完整（末尾 2048 字节内没有 %%EOF）：{official}")

    tmp.replace(final)
    return final, official, size, True


def fetch_canvas_pdf(
    client: JacarClient,
    entries: list[ViewerEntry],
    dest_dir: Path,
    *,
    origin: str,
    official: str,
    key: str = "",
    width: int = 0,
    progress=None,
    allow_existing: bool = True,
) -> tuple[Path, str, int, bool]:
    """把逐页 IIIF 影像合成一个 PDF（国立「纯图片型」记录走这条路）。

    jp2 原图 4960×3488，按需向 IIIF 服务要指定宽度的 JPEG。
    三件事保证不白干活：已合成过就直接返回；每页先落缓存，中途失败重跑只补缺的页；
    最后写 .part 再原子替换，半截文件不会被当成成品。
    """
    if not entries:
        raise ValueError("没有可合成的页面")

    import shutil

    from PIL import Image

    n = len(entries)
    if not width:
        width = 1600 if n <= 100 else 1100

    stem = (key or "pages").replace(":", "_")
    out = dest_dir / official
    if allow_existing and out.is_file() and out.stat().st_size > 0:
        return out, official, out.stat().st_size, False

    cache = dest_dir / f".{stem}.pages"
    cache.mkdir(parents=True, exist_ok=True)

    pages: list[Path] = []
    for i, e in enumerate(entries, 1):
        p = cache / f"{i:04d}.jpg"
        if not (p.is_file() and p.stat().st_size > 0):
            rel = (f"{e.path}/full/{width},/0/default.jpg"
                   if e.path.endswith(".jp2") else e.path)
            url = rel if rel.startswith("http") else urljoin(origin, rel)
            resp = client.get(url)
            resp.raise_for_status()
            data = resp.content
            try:
                with Image.open(io.BytesIO(data)) as check:
                    check.verify()
            except Exception as exc:
                raise RuntimeError(f"IIIF 影像不是合法图片（{e.path}）：{exc}") from exc
            p_tmp = p.with_suffix(".jpg.tmp")
            try:
                p_tmp.write_bytes(data)
                os.replace(p_tmp, p)
            except Exception:
                p_tmp.unlink(missing_ok=True)
                raise
        pages.append(p)
        if progress:
            progress(i, n)

    if allow_existing:
        tmp = dest_dir / f".{stem}.part"
    else:
        tmp = dest_dir / f".{stem}.assembled.pdf"

    images: list[Image.Image] = []
    try:
        for p in pages:
            src = Image.open(p)
            try:
                if src.mode not in ("RGB", "L"):
                    im = src.convert("RGB")
                else:
                    im = src
                    src = None
            finally:
                if src is not None:
                    src.close()
            images.append(im)

        if len(images) == 1:
            images[0].save(tmp, "PDF", resolution=150)
        else:
            images[0].save(
                tmp, "PDF", save_all=True, append_images=images[1:], resolution=150
            )
    finally:
        for im in images:
            try:
                im.close()
            except Exception:
                pass

    if allow_existing:
        tmp.replace(out)
        result = out
    else:
        result = tmp
    shutil.rmtree(cache, ignore_errors=True)
    return result, official, result.stat().st_size, True


def download_pdf(
    client: JacarClient,
    refcode: str,
    dest_dir: Path,
    *,
    viewer_url: str | None = None,
    display_name: str | None = None,
    key: str = "",
) -> tuple[Path, str, int]:
    """解析 + 落盘。返回 (落盘路径, 官方文件名, 字节数)。

    viewer_url 缺省时才退回 /das/image/{refcode}；相对 path 按该链接的 origin 拼，
    这样国立（digital.archives.go.jp）不会拼到 JACAR 域名下。
    """
    import time

    target = viewer_target(refcode, viewer_url)
    entries: list[ViewerEntry] = []
    last: Exception | None = None
    for attempt in range(3):
        try:
            entries = resolve_pdf_entry(client, refcode, viewer_url)
            if entries:
                break
        except Exception as exc:                          # noqa: BLE001
            last = exc
            time.sleep(5 * (attempt + 1))
    if not entries:
        raise last or RuntimeError(
            f"取件页没有给出可下载内容（{target}）：可能是簿冊级、只有逐页图，或结构变了"
        )

    path, official, size, _new = fetch_pdf(
        client, entries[0], dest_dir,
        viewer_url=target, refcode=refcode, display_name=display_name, key=key,
    )
    return path, official, size


# ── 目錄.md ────────────────────────────────────────────
def fetch_meta(client: JacarClient, refcode: str) -> dict[str, str]:
    return parse_meta(client.text(f"{BASE}/das/meta/{refcode}"))


def build_meta_md(meta: dict[str, str], refcode: str, *, detailed: bool = False) -> str:
    blocks: list[str] = []

    if detailed and meta.get("階層"):
        blocks += ["階層", meta["階層"]]

    for key in META_ORDER:
        val = meta.get(key)
        if val:
            blocks += [key, val]

    blocks += ["URIをコピー", f"{BASE}/das/meta/{refcode}"]

    cite = meta.get("引用例")
    if cite:
        label = "論文などへの引用例" if detailed else "引用例をコピー"
        blocks += [label, cite]

    out: list[str] = []
    for i in range(0, len(blocks), 2):
        label, val = blocks[i], blocks[i + 1]
        out.append(f"{label}\n\n{val}\n")
    return "\n".join(out).rstrip() + "\n"


def _meta_refcode(path: Path) -> str | None:
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"レファレンスコード[\s\S]{0,60}?([A-Z]\d{11})", txt)
    if m:
        return m.group(1)
    m = REF_RE.search(txt)
    return m.group(0) if m else None


def write_meta_md(
    client: JacarClient,
    refcode: str,
    dest: Path,
    *,
    detailed: bool | None = None,
) -> int:
    dest = Path(dest)
    if detailed is None:
        detailed = dest.name in ("目錄詳細情報.md", "目录詳細情報.md")

    if dest.is_file() and dest.stat().st_size > 0:
        existing_ref = _meta_refcode(dest)
        if existing_ref == refcode:
            return 0
        if existing_ref is not None:
            raise RuntimeError(
                f"目标著录文件已属于其他条目（{existing_ref}），拒绝覆盖：{dest}"
            )
        raise RuntimeError(f"目标著录文件已存在且无法确认所属条目，拒绝覆盖：{dest}")

    meta = fetch_meta(client, refcode)
    text = build_meta_md(meta, refcode, detailed=detailed)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, dest)
    return len(meta.get("内容", ""))
