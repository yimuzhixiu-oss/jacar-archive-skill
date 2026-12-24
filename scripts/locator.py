"""按簿冊标题在史料库中查找「件名级」目录。

不依赖館/系列/門/類/項 的逐级拼接——本地目录名未必与 JACAR 階層逐字一致
（整理时改过名、手打误差、用字习惯不同），逐级走容易中途断掉。
改为：用簿冊标题第一段在库中找同名目录，階層只用于消歧与事后核对。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from naming import (
    book_segments, fit_name, hier_key, is_noise_dir, match_existing,
    sanitize, to_old_style,
)


@dataclass(slots=True)
class LocateResult:
    kind: str                        # found | uncertain | ambiguous | missing
    base: Path | None                # found / uncertain 时的件名级目录
    candidates: list[Path]           # ambiguous 时的全部候选
    item_name: str                   # 簿冊标题第一段
    notes: list[str] = field(default_factory=list)
    suggested_parent: Path | None = None   # missing 时建议的上级（通常是「項」级）
    mismatches: list[str] = field(default_factory=list)  # 与階層对不上的地方


def _scan(root: Path, max_depth: int, extra_skip: set[str] | None) -> list[Path]:
    """一次遍历收集所有候选目录，跳过噪声目录并限制深度。"""
    root_depth = len(root.parts)
    out: list[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        cur = Path(dirpath)
        if len(cur.parts) - root_depth >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if not is_noise_dir(d, extra_skip))
        out.extend(cur / d for d in dirnames)
    return out


def _filter_by_hierarchy(cands: list[Path], hierarchy: list[str], root: Path) -> list[Path]:
    """多个同名时，用階層最后两级（類、項）挑父目录对得上的。"""
    hints = [hier_key(h) for h in hierarchy[-2:] if h and hier_key(h)]
    if not hints:
        return cands
    out: list[Path] = []
    for c in cands:
        try:
            parents = [hier_key(p) for p in c.relative_to(root).parent.parts]
        except ValueError:
            continue
        matched = False
        for h in hints:
            for pk in parents:
                if not h or not pk:
                    continue
                if h == pk or (
                    len(h) >= 2 and len(pk) >= 2 and (h in pk or pk in h)
                ):
                    matched = True
                    break
            if matched:
                break
        if matched:
            out.append(c)
    return out


def _level_mismatches(base: Path, root: Path, hierarchy: list[str]) -> list[str]:
    """把命中路径的上级与階層逐级对一遍，有出入就列出来。

    只比前两级（館、系列）——这两级在各馆之间最稳定；門/類/項 的本地命名
    常被整理者改过，差异属正常，不当作问题上报。
    另外若层级明显比階層浅，也提示出来。
    """
    if not hierarchy:
        return []
    try:
        parts = base.relative_to(root).parts
    except ValueError:
        return ["命中路径不在根目录之下"]

    out: list[str] = []
    for i, want in enumerate(hierarchy[:2]):
        if i >= len(parts) - 1:      # 最后一段是件名目录本身，不比
            break
        if hier_key(parts[i]) != hier_key(want):
            out.append(f"第 {i + 1} 级「{parts[i]}」与階層「{want}」对不上")
    if len(parts) - 1 < len(hierarchy) - 1:
        out.append(f"层级比階層浅（本地 {len(parts) - 1} 级，階層 {len(hierarchy)} 级）")
    return out


def find_item_dir(
    root: Path,
    title: str,
    hierarchy: list[str],
    *,
    extra_skip: set[str] | None = None,
    max_depth: int = 8,
) -> LocateResult:
    """在 root 下查找簿冊所属的件名级目录。"""
    segs = book_segments(title)
    item = segs[0] if segs else ""
    if not item:
        return LocateResult("missing", None, [], "", ["簿冊标题为空，无法定位"])

    dirs = _scan(root, max_depth, extra_skip)
    by_key: dict[str, list[Path]] = {}
    for d in dirs:
        by_key.setdefault(hier_key(d.name), []).append(d)

    cands = by_key.get(hier_key(item), [])
    if len(cands) == 1:
        mm = _level_mismatches(cands[0], root, hierarchy)
        return LocateResult("uncertain" if mm else "found", cands[0], cands, item,
                            [f"库里「{cands[0].name}」只此一处"], None, mm)

    if len(cands) > 1:
        filtered = _filter_by_hierarchy(cands, hierarchy, root)
        if len(filtered) == 1:
            mm = _level_mismatches(filtered[0], root, hierarchy)
            return LocateResult("uncertain" if mm else "found", filtered[0], cands, item,
                                [f"库里有 {len(cands)} 处同名，已按階層的類/項锁定"],
                                None, mm)
        return LocateResult("ambiguous", None, filtered or cands, item,
                            [f"库里有 {len(cands)} 处同名目录，无法自行判断"])

    # 一个都没有：用階層末级（項）给个建议上级
    parent = None
    for want in reversed(hierarchy):
        key = hier_key(want)
        if not key:
            continue
        hits = by_key.get(key, [])
        if len(hits) == 1:
            parent = hits[0]
            break

    note = f"库里还没有「{item}」这个件名目录"
    if parent:
        note += f"，最接近的上级是「{parent.name}」"
    return LocateResult("missing", None, [], item, [note], parent)


# ── 建链：按 layers 决定往上建几层 ──────────────────────
@dataclass(slots=True)
class Placement:
    book_dir: Path
    item_dir: Path              # 簿冊的父目录（件名级）
    chain: list[Path]           # root → … → 簿冊
    created: list[Path]         # 需要新建的（含簿冊）
    kept: list[Path]            # 复用到的已有目录


def expand_chain(
    hier_names: list[str],
    book_title: str,
    layers: str | int | None,
) -> list[str]:
    """把「階層 + 件名/簿冊」展开成要逐级创建的目录名。

    layers=None   只用标题段（旧行为：在 base 下建簿冊）
           "full" 階層全建，再接标题段
           "book" 只建簿冊那几段（跳过件名）
           N      建到階層第 N 级，再接标题段
    """
    segs = book_segments(book_title)
    if not segs:
        return []
    if layers in (None, ""):
        return segs
    if layers == "book":
        return segs[1:] if len(segs) > 1 else segs
    if layers == "full":
        return list(hier_names) + segs
    try:
        n = int(layers)
    except (TypeError, ValueError):
        raise ValueError(f"layers 只能是 full / book / 数字，收到 {layers!r}")
    return list(hier_names[: max(0, n)]) + segs


def build_chain(
    root: Path,
    names: list[str],
    *,
    oldstyle: bool = False,
    max_name_bytes: int = 240,
) -> Placement:
    """从 root 逐级下钻；已有目录复用，缺的记入 created（本函数不建目录）。"""
    cur = root
    chain = [root]
    created: list[Path] = []
    kept: list[Path] = []

    for raw in names:
        name = sanitize(to_old_style(raw) if oldstyle else raw)
        name, _ = fit_name(name, max_name_bytes)
        if not name:
            continue
        hit = match_existing(cur, name, key=hier_key)
        if hit is not None:
            kept.append(hit)
            cur = hit
        else:
            cur = cur / name
            created.append(cur)
        chain.append(cur)

    item_dir = chain[-2] if len(chain) >= 2 else root
    return Placement(cur, item_dir, chain, created, kept)
