"""页面解析：检索页 → Book/Record；详情页 → 字段字典；阅览页 → 内容列表。

所有解析都遵循"主选择器 → 结构漂移回退 → 明确报错"三层，不静默返回空。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

from bs4 import BeautifulSoup

REF_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]\d{11}(?![0-9])")
# 階層里的容器节点（CA…／BA…）：2 字母 + 10 位，与资料编号互不重叠
NODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{10}(?![0-9])")
COUNT_RE = re.compile(r"data-count=\"(\d+)\"")
DATE_RE = COUNT_RE  # 兼容旧名称


class ParseDrift(RuntimeError):
    """页面结构发生变化，继续跑只会产出错数据，必须停下来。"""


# ── 数据结构 ────────────────────────────────────────────
@dataclass(slots=True)
class HierNode:
    name: str
    meta_id: str | None = None
    kind: str = "node"             # ref = 簿冊/件名；node = 容器（CA…）；unknown


@dataclass(slots=True)
class Record:
    refcode: str
    kind: str                      # 簿冊 / 件名 / unknown
    title: str
    hierarchy: list[HierNode]
    summary: dict[str, str]        # 規模 / 所蔵館における請求番号 / 内容 …
    csv_id: str                    # aj11/B03…
    viewer_url: str | None
    page_no: int = 1
    row_no: int = 0

    @property
    def is_book(self) -> bool:
        return self.kind == "簿冊"

    @property
    def content(self) -> str:
        return self.summary.get("内容", "")


@dataclass(slots=True)
class SearchPage:
    records: list[Record]
    total: int
    page_no: int
    has_next: bool
    last_page: int
    drift: list[str] = field(default_factory=list)   # 结构漂移告警


@dataclass(slots=True)
class ViewerEntry:
    content_id: str
    name: str          # 官方文件名
    kind: str          # pdf / image …
    path: str          # /content/item/…
    size: str = ""
    fmt: str = ""


# ── 工具 ────────────────────────────────────────────────
def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def clean(s: str) -> str:
    return nfc(s).strip(" \u3000\n\t\r")


def _label(raw: str) -> str:
    return clean(raw).strip("[]［］ ")


# ── 检索页 ──────────────────────────────────────────────
def parse_search(html: str, page_no: int = 1) -> SearchPage:
    soup = BeautifulSoup(html, "html.parser")
    drift: list[str] = []

    # 先算 total：即使行选择器整个失效，只要页面声明有结果就必须报漂移
    cnt = soup.select_one(".archive-result-header__count-total .count-number[data-count]")
    total: int | None = None
    if cnt and cnt.get("data-count"):
        try:
            total = int(cnt["data-count"])
        except (TypeError, ValueError):
            total = None
    if total is None:
        m = COUNT_RE.search(html)
        if m:
            total = int(m.group(1))

    rows = soup.select("li.archive-result-table__body-item")
    records: list[Record] = []

    if not rows and total is not None and total > 0:
        raise ParseDrift(
            f"检索页显示 {total} 条结果，却一行都没解析到；页面结构可能变了。"
        )

    if rows:
        for idx, row in enumerate(rows, 1):
            kind_el = row.select_one(".cmn-category-label__text")
            title_el = row.select_one(".result-header__title")
            if title_el is None:
                drift.append(f"第 {idx} 行没有标题，已跳过")
                continue
            title = clean(title_el.get_text("", strip=True))

            info = {}
            for it in row.select(".result-info__item"):
                dt, dd = it.select_one("dt"), it.select_one("dd")
                if dt and dd:
                    info[_label(dt.get_text())] = clean(dd.get_text("", strip=True))
            refcode = info.get("レファレンスコード", "")
            if not refcode:
                m = REF_RE.search(row.get_text(" ", strip=True))
                refcode = m.group(0) if m else ""
            if not refcode:
                drift.append(f"第 {idx} 行取不到编号，已跳过：{title[:20]}")
                continue

            summary = {}
            for it in row.select(".result-summary__item"):
                dt, dd = it.select_one("dt"), it.select_one("dd")
                if dt and dd:
                    summary[_label(dt.get_text())] = clean(dd.get_text("", strip=True))

            tree = []
            for a in row.select(".result-tree__item-label a"):
                href = a.get("href", "")
                name = clean(a.get_text("", strip=True))
                ref = REF_RE.search(href)
                if ref:
                    tree.append(HierNode(name, ref.group(0), "ref"))
                    continue
                node = NODE_RE.search(href)
                if node:
                    tree.append(HierNode(name, node.group(0), "node"))
                    continue
                tree.append(HierNode(name))

            csv_input = row.select_one("input.csv-export")
            img = row.select_one(".cell-image a.result-image-link")

            records.append(
                Record(
                    refcode=refcode,
                    kind=clean(kind_el.get_text()) if kind_el else "unknown",
                    title=title,
                    hierarchy=tree,
                    summary=summary,
                    csv_id=csv_input.get("value", "") if csv_input else "",
                    viewer_url=img.get("href") if img else None,
                    page_no=page_no,
                    row_no=idx,
                )
            )
    # 总数与分页
    if total is None:
        total = len(records)
        drift.append("未能读到检索结果总数，以本页条数代替")

    nums = [int(a.get_text(strip=True)) for a in soup.select("nav.pager a.pager__num")
            if a.get_text(strip=True).isdigit()]
    last_page = max(nums) if nums else 1
    has_next = bool(soup.select_one("nav.pager a.pager__item--next")) or page_no < last_page

    return SearchPage(records=records, total=total, page_no=page_no,
                      has_next=has_next, last_page=last_page, drift=drift)


# ── 详情页 ──────────────────────────────────────────────
FIELD_ALIASES = {
    "件名": "件名標題",
    "階層": "階層",
    "レファレンスコード": "レファレンスコード",
    "所蔵館における請求番号": "所蔵館における請求番号",
    "言語": "言語",
    "作成者名称": "作成者名称",
    "作成者": "作成者名称",
    "資料作成年月日": "資料作成年月日",
    "作成年月日": "資料作成年月日",
    "規模": "規模",
    "画像数": "規模",
    "組織歴/履歴": "組織歴/履歴",
    "内容": "内容",
    "URI": "URI",
}


def parse_hierarchy(html: str) -> list[HierNode]:
    """详情页的「階層」，**不含资料自身**。

    末级一般是簿冊（`ref`）；材料群、系列等上级是容器节点（`node`，CA… 形式）。
    """
    soup = BeautifulSoup(html, "html.parser")
    ol = soup.select_one("ol.detail-header__main-tree-list")
    if ol is None:
        return []
    nodes: list[HierNode] = []
    for li in ol.select("li"):
        a = li.select_one(".detail-header__main-tree-item-label a")
        if a is None:
            continue
        name = clean(a.get_text("", strip=True))
        if not name:
            continue
        href = a.get("href", "")
        ref = REF_RE.search(href)
        if ref:
            nodes.append(HierNode(name, ref.group(0), "ref"))
            continue
        node = NODE_RE.search(href)
        nodes.append(HierNode(name, node.group(0), "node") if node else HierNode(name))
    return nodes


def parse_meta(html: str) -> dict[str, str]:
    """详情页字段。用 dl/dt→dd 通用扫描，不绑定具体 class。"""
    soup = BeautifulSoup(html, "html.parser")
    out: dict[str, str] = {}

    for dt in soup.find_all("dt"):
        key_raw = _label(dt.get_text(" ", strip=True))
        key = FIELD_ALIASES.get(key_raw, key_raw)
        dd = dt.find_next_sibling("dd")
        if not dd:
            parent = dt.parent
            dd = parent.find_next_sibling("dd") if parent else None
        if not dd:
            continue
        # 用空分隔符拼接，避免把 span 边界变成空格；再统一压空白
        raw = dd.get_text("", strip=False)
        val = re.sub(r"\s+", " ", raw).strip()
        if key and val and key not in out:
            out[key] = val

    # 引用例：站点把整句拆成多个 span；页面有两个复制框（URI 在前、引用例在后）
    for box in soup.select(".archive-detail-section__data-copy-input"):
        for p in box.find_all("p"):
            txt = re.sub(r"\s+", " ", p.get_text("", strip=False)).strip()
            if "JACAR" in txt:
                out["引用例"] = txt
                break
        if "引用例" in out:
            break
    if "引用例" not in out:
        text = soup.get_text(" ", strip=False)
        m = re.search(
            r"「.+?」\s*JACAR\s*\(アジア歴史資料センター\)\s*Ref\.\s*[A-Z]\d{11}[^\n]{0,300}",
            text,
        )
        if m:
            out["引用例"] = clean(re.sub(r"\s+", " ", m.group(0)))

    return out


# ── 阅览页 ──────────────────────────────────────────────
def _extract_js_array(html: str, varname: str) -> list | None:
    """按括号配平从 `var name = [` 起截取完整 JSON 数组。"""
    idx = html.find(f"var {varname}")
    if idx < 0:
        idx = html.find(varname)
        if idx < 0:
            return None

    n = len(html)

    # 找数组起始 '[' 时也要跳过字符串与注释，避免注释里的 '[' 被误认为起点
    i = idx
    while i < n and html[i] != "[":
        ch = html[i]
        if ch in "\"'":
            quote = ch
            i += 1
            while i < n:
                if html[i] == "\\":
                    i += 2
                    continue
                if html[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = html[i + 1]
            if nxt == "/":
                nl = html.find("\n", i + 2)
                i = n if nl < 0 else nl + 1
                continue
            if nxt == "*":
                end = html.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
        i += 1
    if i >= n:
        return None
    start = i

    depth = 0
    in_str = False
    quote = ""
    esc = False
    i = start
    buf: list[str] = []
    while i < n:
        ch = html[i]
        if in_str:
            buf.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            i += 1
            continue
        if ch in "\"'":
            in_str, quote = True, ch
            buf.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = html[i + 1]
            if nxt == "/":
                nl = html.find("\n", i + 2)
                i = n if nl < 0 else nl + 1
                buf.append("\n")
                continue
            if nxt == "*":
                end = html.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
        buf.append(ch)
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads("".join(buf))
                except json.JSONDecodeError:
                    return None
        i += 1
    return None


def parse_viewer(html: str) -> list[ViewerEntry]:
    data = _extract_js_array(html, "najContentList")
    if data is None:
        return []

    out: list[ViewerEntry] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        path = ""
        source = item.get("source") or {}
        if isinstance(source, dict):
            items = source.get("items") or []
            if items and isinstance(items[0], dict):
                path = (items[0].get("source") or {}).get("id") or ""
        path = path or item.get("path") or ""

        cid = str(item.get("id") or item.get("contentId") or "")
        name = item.get("contentName") or item.get("name") or ""
        raw_type = str(item.get("type") or "").strip().lower()
        fmt = str(item.get("format") or "").strip().lower()
        path_l = path.lower()
        kind = raw_type or fmt
        if "pdf" in kind:
            kind = "pdf"
        elif "iiif" in kind:
            kind = "iiifcanvas"
        elif (
            not raw_type
            and "image" in fmt
            and (path_l.endswith(".jp2") or "/iiif/" in path_l)
        ):
            kind = "iiifcanvas"
        elif "image" in kind or kind.endswith(("jpg", "jpeg", "png", "tif", "tiff")):
            kind = "image"

        if path or name:
            out.append(ViewerEntry(content_id=cid, name=name, kind=kind,
                                   path=path, size=str(item.get("size") or ""),
                                   fmt=str(item.get("format") or "")))
    return out
