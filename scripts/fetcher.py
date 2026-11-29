"""下载与生成：CSV 三步导出、PDF 直链、目錄.md。"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from urllib.parse import urljoin, urlparse

from client import BASE, JacarClient
from parser import ViewerEntry, parse_meta, parse_viewer

SKIP_KEYS = {"階層", "URI", "引用例"}

META_ORDER = [
    "件名標題", "レファレンスコード", "所蔵館における請求番号", "言語",
    "作成者名称", "資料作成年月日", "規模", "組織歴/履歴", "内容",
]


# ── CSV ────────────────────────────────────────────────
def export_csv(client: JacarClient, fond: str, dest: Path) -> int:
    """三步导出整册材料清单；返回数据行数（不含表头）。"""
    from client import RateLimited  # 局部导入避免循环

    client.get(f"{BASE}/aj/search?fond={fond}")

    ids: list[str] = []
    try:
        resp = client.post(f"{BASE}/aj/ajax/search/csv", data={"isall": "1", "idaction": ""})
        ids = json.loads(resp.text)
    except (json.JSONDecodeError, ValueError, RateLimited):
        ids = []

    if not ids:
        # 回退：按页面上的 csv-export value 逐条提交
        ids = [f"aj11/{fond}"]

    resp = client.post(f"{BASE}/aj/download", data={"ids": ",".join(ids)})
    resp.raise_for_status()
    body = resp.content
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)          # 原字节落盘，保留 BOM 与引号风格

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


def resolve_pdf_entry(
    client: JacarClient,
    refcode: str,
    viewer_url: str | None = None,
) -> list[ViewerEntry]:
    """取该条可下载的 PDF。

    只认 `kind == "pdf"`：国立有些记录（如「表紙・目次」）只提供逐页图
    （`iiifcanvas` / .jp2），没有整本 PDF。这种情况返回空，由上层记入跳过，
    而不是把图片当 PDF 拉下来再报「不是 PDF」。
    """
    html = client.text(viewer_target(refcode, viewer_url))
    return [e for e in parse_viewer(html) if e.kind == "pdf" and e.path]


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
    if head[:4] != b"%PDF":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"下载到的不是 PDF（前 5 字节 {head!r}）")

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
) -> tuple[Path, str, int, bool]:
    """把逐页 IIIF 影像合成一个 PDF（国立「纯图片型」记录走这条路）。

    jp2 原图 4960×3488，按需向 IIIF 服务要指定宽度的 JPEG。
    三件事保证不白干活：已合成过就直接返回；每页先落缓存，中途失败重跑只补缺的页；
    最后写 .part 再原子替换，半截文件不会被当成成品。
    """
    import shutil

    from PIL import Image

    n = len(entries)
    if not width:
        width = 1600 if n <= 100 else 1100

    out = dest_dir / official
    if out.is_file() and out.stat().st_size > 0:
        return out, official, out.stat().st_size, False

    cache = dest_dir / f".{key or 'pages'}.pages"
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
            p.write_bytes(resp.content)
        pages.append(p)
        if progress:
            progress(i, n)

    images = []
    for p in pages:
        with Image.open(p) as im:
            images.append(im.convert("RGB"))

    tmp = dest_dir / f".{key or 'pages'}.part"
    if len(images) == 1:
        images[0].save(tmp, "PDF", resolution=150)
    else:
        images[0].save(tmp, "PDF", save_all=True, append_images=images[1:], resolution=150)
    tmp.replace(out)
    for im in images:
        im.close()
    shutil.rmtree(cache, ignore_errors=True)
    return out, official, out.stat().st_size, True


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


def write_meta_md(client: JacarClient, refcode: str, dest: Path) -> int:
    meta = fetch_meta(client, refcode)
    dest.write_text(build_meta_md(meta, refcode), encoding="utf-8")
    return len(meta.get("内容", ""))
