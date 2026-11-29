#!/usr/bin/env python3
"""JACAR 史料批量下载 —— 命令行入口。

    jacar.py probe  <URL或fond号>
    jacar.py plan   <URL或fond号> --base <目录>
    jacar.py run    --plan <plan.json> --confirm
    jacar.py verify --base <目录>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))


def _ensure_utf8_stdout() -> None:
    """Windows 控制台默认可能是 GBK，输出日文/全角字符会抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


_ensure_utf8_stdout()

import report                                              # noqa: E402
from client import BASE, RateLimited, make_client          # noqa: E402
from fetcher import (                                      # noqa: E402
    download_pdf, export_csv, fetch_canvas_pdf, fetch_pdf, origin_of,
    resolve_pdf_entry, viewer_target, write_meta_md,
)
from locator import build_chain, expand_chain, find_item_dir  # noqa: E402
from naming import (                                       # noqa: E402
    apply_parent_padding, compose_book_names, compose_title_body,
    compose_with_profile, fit_name, load_profile, resolve_book_dir, sanitize,
    to_old_style, variant_key,
)
from parser import REF_RE, parse_hierarchy, parse_search, parse_viewer  # noqa: E402
from store import AlreadyRunning, Manifest                 # noqa: E402

SKILL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILES = SKILL_ROOT / "references" / "profiles"
DEFAULT_CSV = "選擇材料.csv"
DEFAULT_META = "目錄.md"


# ── 基础 ────────────────────────────────────────────────
@dataclass(slots=True)
class Target:
    kind: str        # book（?fond=） | ref（资料编号） | img（国立影像 ID）
    value: str


def parse_target(target: str) -> Target:
    t = target.strip()

    m = re.search(r"[?&]fond=([A-Za-z0-9]+)", t)
    if m:
        return Target("book", m.group(1))

    m = re.search(r"/das/(?:meta|image)/([A-Z]\d{11})", t)
    if m:
        return Target("ref", m.group(1))

    if REF_RE.fullmatch(t):
        return Target("ref", t)

    m = re.search(r"digital\.archives\.go\.jp/img/(\d+)", t)
    if m:
        return Target("img", m.group(1))

    raise SystemExit(
        f"看不懂这个地址：{target}\n"
        "可以给：检索页链接（含 fond=）、/das/meta/ 链接、11 位资料编号，"
        "或国立影像页链接（/img/{id}）。"
    )


def _unique_path(path: Path) -> Path:
    """同名文件已存在时，给一个带序号的新名字，避免覆盖。"""
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    i = 2
    while True:
        cand = path.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
        i += 1


def fetch_all(client, fond: str) -> tuple[list, int]:
    records, total, page = [], 0, 1
    drift: list[str] = []
    while True:
        html = client.text(f"{BASE}/aj/search?fond={fond}&page={page}")
        sp = parse_search(html, page)
        records.extend(sp.records)
        drift.extend(sp.drift)
        total = sp.total
        if not sp.has_next or page >= sp.last_page:
            break
        page += 1

    if drift:
        print(f"⚠ 解析时有 {len(drift)} 处异常，结果可能不全：")
        for d in drift[:5]:
            print(f"  · {d}")
        if len(drift) > 5:
            print(f"  …… 另有 {len(drift) - 5} 处，页面结构可能变了")
    return records, total


def split_book(records: list) -> tuple[object | None, list]:
    book = next((r for r in records if r.is_book), records[0] if records else None)
    items = [r for r in records if r is not book]
    return book, items


def existing_refcodes(d: Path) -> set[str]:
    if not d.is_dir():
        return set()
    out: set[str] = set()
    for p in d.rglob("*"):
        if p.is_file() and p.suffix.lower() == ".pdf":
            m = REF_RE.search(p.name)
            if m:
                out.add(m.group(0))
    return out


def dir_refcodes(d: Path, meta_name: str = DEFAULT_META, recursive: bool = True) -> set[str]:
    """目录里能认定的 refcode：先看 PDF 名，再看 目錄.md 里的字段。

    recursive=False 只看本层，用于「全巻一册」扁平存放的场合，
    避免把子目录里别的条目的 refcode 误算进来。
    """
    out: set[str] = set()
    if not d.is_dir():
        return out
    walker = d.rglob("*") if recursive else d.iterdir()
    for p in walker:
        if p.is_file() and p.suffix.lower() == ".pdf":
            m = REF_RE.search(p.name)
            if m:
                out.add(m.group(0))
    meta = d / meta_name
    if meta.is_file():
        try:
            txt = meta.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"レファレンスコード[\s\S]{0,60}?([A-Z]\d{11})", txt)
            if m:
                out.add(m.group(1))
        except OSError:
            pass
    return out


# ── probe ───────────────────────────────────────────────
def cmd_probe(args) -> int:
    fond = parse_target(args.target).value
    client = make_client(delay=args.delay)
    rows: list[tuple[str, bool, str]] = []

    records, total = fetch_all(client, fond)
    book, items = split_book(records)
    if not items:
        if len(records) == 1 and records[0].kind == "件名":
            ref = records[0].refcode
            print(f"{ref} 是一件，不是簿冊——它下面本来就没有子条目。\n")
            print("  要下这一件：plan {0} --only-item --layers <层数>".format(ref))
            print("  要下整冊：先 plan {0}，脚本会说明它属于哪一冊、共几件".format(ref))
            return 2
        print("这个簿冊下面没有可下载的条目（可能未数字化）。")
        return 1
    first = items[0]

    html = client.text(f"{BASE}/das/meta/{first.refcode}")
    ok = "レファレンスコード" in html or first.refcode in html
    rows.append(("详情页", ok, "字段齐全" if ok else "读不到字段"))

    from fetcher import absolutize, viewer_target
    try:
        entries = resolve_pdf_entry(client, first.refcode, first.viewer_url)
        rows.append(("阅览页", bool(entries), f"{len(entries)} 个内容项"))
    except Exception as exc:                                # noqa: BLE001
        rows.append(("阅览页", False, str(exc)[:60]))
        entries = []

    if entries:
        e = entries[0]
        rows.append(("官方 PDF", e.kind == "pdf", f"{e.name}（{e.size or '?'}）"))
        url = absolutize(viewer_target(first.refcode, first.viewer_url), e.path)
        try:
            r = client.get(url, headers={"Range": "bytes=0-1023"})
            is_pdf = r.status_code in (200, 206) and r.content[:4] == b"%PDF"
            rows.append(("直接下载", is_pdf, f"HTTP {r.status_code}，前 4 字节 {r.content[:4]!r}"))
            # 206 本身就证明服务器接受了 Range，即使没声明 accept-ranges
            ranges = r.headers.get("accept-ranges") or ""
            support = r.status_code == 206 or "bytes" in ranges.lower()
            rows.append(("断点续传", support, "支持（返回 206）" if r.status_code == 206 else (ranges or "不支持")))
        except Exception as exc:                            # noqa: BLE001
            rows.append(("直接下载", False, str(exc)[:60]))

    print(report.render_probe(rows, first.refcode, first.title))
    print(f"\n（这一册共 {total} 条，其中 {len(items)} 条要下载）")
    return 0


# ── locate（只读，不写任何文件）──────────────────────────
def cmd_locate(args) -> int:
    fond = parse_target(args.target).value
    root = _resolve_root(args, load_config())
    if root is None:
        print(
            "还没有确定史料放在哪个目录。先问用户要放在哪，再执行：\n"
            '  jacar.py config --root "<用户给的目录>"\n'
            '只想看这一次的定位：jacar.py locate <target> --root "<目录>"'
        )
        return 2

    client = make_client(delay=args.delay)
    records, _ = fetch_all(client, fond)
    book, _items = split_book(records)
    if book is None:
        raise SystemExit("检索页没有任何结果。")

    res = find_item_dir(root, book.title, [n.name for n in book.hierarchy])
    print(report.render_locate(res, root, fond=fond, book_title=book.title))
    return 0 if res.kind == "found" else 2


# ── plan ────────────────────────────────────────────────
def _resolve_root(args, cfg: dict) -> Path | None:
    raw = getattr(args, "root", None) or cfg.get("root")
    if not raw:
        return None
    p = Path(raw).expanduser().resolve()
    return p if p.is_dir() else None


def resolve_book_ref(client, target: Target, args) -> tuple[str, str | None]:
    """把用户给的入口解析成 (簿冊 ref, 件名 ref 或 None)。"""
    if getattr(args, "book", None):
        return args.book, (target.value if target.kind == "ref" else None)

    if target.kind == "book":
        return target.value, None

    if target.kind == "img":
        raise SystemExit(
            "这是国立影像页（/img/{id}），看不出对应的资料编号。\n"
            "请改用检索页链接或 /das/meta/{编号}。"
        )

    ref = target.value
    nodes = parse_hierarchy(client.text(f"{BASE}/das/meta/{ref}"))
    book_node = next((n for n in reversed(nodes) if n.kind == "ref"), None)
    if book_node is None or book_node.meta_id == ref:
        return ref, None
    return book_node.meta_id, ref


def _layers_previews(root: Path, hier_names: list[str], book_title: str,
                     oldstyle: bool) -> list[tuple[str, str, str]]:
    """三种建法各算一条完整路径，让用户看路径选，不看数字。"""
    opts: list[tuple[str, object]] = [("完整階層", "full")]
    if len(hier_names) >= 2:
        opts.append((f"建到「{hier_names[-2][:12]}」", len(hier_names) - 1))
    opts.append(("只建簿冊", "book"))

    out: list[tuple[str, str, str]] = []
    for i, (label, val) in enumerate(opts, 1):
        place = build_chain(root, expand_chain(hier_names, book_title, val),
                            oldstyle=oldstyle)
        out.append((f"{i}) {label}", str(place.book_dir), f"--layers {val}"))
    return out


def cmd_plan(args) -> int:
    target = parse_target(args.target)
    cfg = load_config()
    root = _resolve_root(args, cfg)
    oldstyle = bool(cfg.get("oldstyle_item_names"))

    explicit_base: Path | None = None
    # 命令行 --base 优先；只有在没配 root 时才退回配置里的 base
    base_arg = args.base or (cfg.get("base") if root is None else None)
    if base_arg:
        explicit_base = Path(base_arg).expanduser().resolve()
        if not explicit_base.is_dir():
            raise SystemExit(f"base 目录不存在：{explicit_base}")

    if explicit_base is None and root is None:
        print(
            "还没有确定史料放在哪个目录。这件事必须问用户，不要替他挑。\n\n"
            "先问清楚两件事：\n"
            "  1. 放在哪个盘（Windows 如 D:／E:，macOS/Linux 如 /Volumes/…）\n"
            "  2. 放在哪个目录（已有史料库就用它的最外层；没有就让用户指定）\n\n"
            "用户答复后再执行，目录不存在会自动创建：\n"
            '  jacar.py config --root "<用户指定的目录>"\n\n'
            "只想这一次换个位置，也可以：\n"
            '  jacar.py plan <target> --base "<件名级目录>"'
        )
        return 2

    client = make_client(delay=args.delay)

    # 入口：整冊直接给 fond；单件先解析出所属簿冊
    book_ref, item_ref = resolve_book_ref(client, target, args)
    fond = book_ref

    records, total = fetch_all(client, book_ref)
    book, items = split_book(records)
    if book is None:
        raise SystemExit("检索页没有任何结果。")

    # 第一问：给的是单件时，先问只下这件还是整冊
    only = bool(getattr(args, "only_item", False))
    whole = bool(getattr(args, "whole_book", False))
    if item_ref and not (only or whole):
        hit = next((r for r in items if r.refcode == item_ref), None)
        print(report.render_scope_question(
            book_ref, book.title, item_ref, hit.title if hit else "", len(items)))
        return 2
    if only:
        if not item_ref:
            raise SystemExit("--only-item 要配合单件入口使用；现在给的是整冊。")
        items = [r for r in items if r.refcode == item_ref]
        if not items:
            raise SystemExit(f"簿冊 {book_ref} 下找不到这一件：{item_ref}")

    warnings: list[str] = []
    locate_info = None
    notes: list[str] = []
    layers = getattr(args, "layers", None)
    if layers not in (None, "", "full", "book") and not str(layers).isdigit():
        print(f"--layers 只能是 full / book / 数字（第几级），收到 {layers!r}")
        return 2
    hier_names = [n.name for n in book.hierarchy]

    if explicit_base is not None:
        base = explicit_base
        book_dir, notes = resolve_book_dir(base, book.title, override=args.book_dir)
    else:
        # 自动定位：用簿冊标题第一段在库中找同名件名目录
        res = find_item_dir(root, book.title, hier_names)
        if res.kind == "ambiguous" or (res.kind == "uncertain" and not args.accept):
            print(report.render_locate(res, root, fond=fond, book_title=book.title))
            return 2
        if res.kind in ("found", "uncertain"):
            base = res.base
            book_dir, notes = resolve_book_dir(base, book.title, override=args.book_dir)
            locate_info = {
                "mode": "auto",
                "root": str(root),
                "item_name": res.item_name,
                "base": str(base),
                "why": ("，" + "；".join(res.notes)) if res.notes else "",
            }
        else:
            # 第二问：目录不存在，问往上建几层
            if not layers:
                print(report.render_layers_question(
                    _layers_previews(root, hier_names, book.title, oldstyle)))
                return 2
            place = build_chain(root, expand_chain(hier_names, book.title, layers),
                                oldstyle=oldstyle)
            book_dir, base = place.book_dir, place.item_dir
            notes = [f"新建 {len(place.created)} 级目录"] if place.created else []
            warnings.append(f"按 --layers {layers} 在库里新建")
            locate_info = {
                "mode": "built",
                "root": str(root),
                "layers": str(layers),
                "base": str(base),
                "book_dir": str(book_dir),
            }

    profile = load_profile(args.profiles or DEFAULT_PROFILES, fond)

    if not book_dir.exists():
        warnings.append(f"「{book_dir.name}」还不存在，会新建")

    scoped = items[: args.limit] if args.limit else items

    # 第一遍：按**整册全量**算目录名。「父项补零」依赖兄弟项，
    # 若只拿截取后的子集算，试跑会建「2.」而全量跑建「2.0」，成为两个目录。
    base_names: list[str] = []
    for r, n in zip(items, compose_book_names(items, profile)):
        n = sanitize(n)
        n, truncated = fit_name(n, args.max_name_bytes)
        if truncated:
            warnings.append(f"名字超长已截断：{r.title[:30]}…")
        base_names.append(n)

    # 同册里存在 X.N 子项时，把 X. 补成 X.0
    names = apply_parent_padding(base_names)[: len(scoped)]

    plans, taken = [], set()
    for r, name in zip(scoped, names):
        if name in taken:
            n = 2
            while f"{name}__{n}" in taken:
                n += 1
            warnings.append(f"同一册里出现重名，已加后缀 __{n}：{name[:24]}")
            name = f"{name}__{n}"
        taken.add(name)

        # PDF 名 = 去掉序号前缀的标题正文（与文件夹不同名）
        if args.pdf_name == "dir":
            pdf_name = f"{name}.pdf"
        else:
            body = compose_title_body(
                r.title,
                mode=profile.get("numbering", "append"),
                tail_rule=bool(profile.get("tail_rule", False)),
                zero_prefix=bool(profile.get("zero_prefix", True)),
            )
            # 先截断标题正文，再补后缀，避免把 ".pdf" 一并截掉
            stem, pdf_truncated = fit_name(sanitize(body), max(1, args.max_name_bytes - 4))
            pdf_name = stem + ".pdf"
            if pdf_truncated:
                warnings.append(f"PDF 名超长已截断：{r.title[:30]}…")
            if pdf_name == ".pdf":
                pdf_name = f"{r.refcode}.pdf"
                warnings.append(f"标题没有正文，PDF 改用编号命名：{r.refcode}")

        # 全巻一册：件名标题与簿冊同名时，不再多套一层子目录
        is_flat = variant_key(r.title) == variant_key(book.title)
        d = book_dir if is_flat else book_dir / name
        skip = d.is_dir() and (r.refcode in dir_refcodes(d, args.meta_name, not is_flat))
        plans.append({
            "refcode": r.refcode,
            "title": r.title,
            "dir_name": name,
            "dir": str(d),
            "flat": is_flat,
            "viewer_url": r.viewer_url,
            "pdf_name": pdf_name,
            "pdf": str(d / pdf_name),
            "pages": r.summary.get("規模") or r.summary.get("画像数") or "",
            "content_chars": len(r.content),
            "skip": skip,
        })

    csv_path = book_dir / args.csv_name
    book_existing = existing_refcodes(book_dir)
    plan = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "schema": 3,
        "locate": locate_info,
        "meta_only": bool(getattr(args, "meta_only", False)),
        "source_url": f"{BASE}/aj/search?fond={fond}",
        "fond": fond,
        "book_title": book.title,
        "book_dir": str(book_dir),
        "book_dir_notes": notes,
        "notes": notes,
        "total": total,
        "csv_path": str(csv_path),
        "csv_name": args.csv_name,
        "csv_rows": total,
        "meta_name": args.meta_name,
        "existing_items": len({p.parent for p in book_dir.rglob("*.pdf")}) if book_dir.is_dir() else 0,
        "already_done": sum(1 for p in plans if p["skip"]),
        "warnings": warnings,
        "items": plans,
    }

    out = base / ".jacar"
    out.mkdir(parents=True, exist_ok=True)
    plan_file = out / f"plan-{fond}.json"
    plan_file.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    print(report.render_plan(plan, base))
    print(f"\n（清单已存到 {plan_file}）")
    return 0


# ── run ─────────────────────────────────────────────────
def cmd_run(args) -> int:
    plan_path = Path(args.plan)
    if not plan_path.is_file():
        raise SystemExit(
            f"找不到清单文件：{plan_path}\n"
            "清单由 plan 生成，先跑一次再执行：\n"
            "  jacar.py plan <target> --layers <层数>"
        )
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    # plan 存在 {base}/.jacar/ 下，其父目录就是 base
    jacar_dir = plan_path.resolve().parent
    root = jacar_dir.parent

    if not args.confirm:
        print("这是预演，什么都没动。真跑请加 --confirm。")
        for it in plan["items"]:
            print(f"  {it['dir_name']}")
        return 0

    client = make_client(delay=args.delay)
    book_dir = Path(plan["book_dir"])
    book_dir.mkdir(parents=True, exist_ok=True)

    # 以磁盘为准建立 refcode → 目录 映射：plan 只是快照，目录被改名过也能认出来
    ref_to_dir: dict[str, Path] = {}
    for d in book_dir.rglob("*"):
        if d.is_dir() and not d.name.startswith("."):
            for r in dir_refcodes(d, plan["meta_name"]):
                ref_to_dir.setdefault(r, d)

    stats = {"dirs": 0, "downloaded": 0, "pdf": 0, "csv": 0, "skipped": 0,
             "no_pdf": [], "dups": 0, "failed": [], "elapsed": ""}
    t0 = time.monotonic()
    seen_content: dict[str, Path] = {}

    try:
        with Manifest(root) as mf:
            mf.book(plan["fond"]).update({
                "title": plan["book_title"], "dir": str(book_dir), "source": plan["source_url"],
            })
            mf.save()

            # 1) CSV
            csv_path = Path(plan["csv_path"])
            if csv_path.is_file() and csv_path.stat().st_size > 0:
                stats["skipped"] += 1
                print(f"清单已有，跳过：{csv_path.name}")
            else:
                try:
                    rows = export_csv(client, plan["fond"], csv_path)
                    stats["csv"] = 1
                    stats["downloaded"] += 1
                    print(f"清单已导出：{csv_path.name}（{rows} 行）")
                except RateLimited:
                    raise
                except Exception as exc:                    # noqa: BLE001
                    stats["failed"].append((plan["fond"], "材料清单", str(exc)[:60]))

            # 2) 逐条
            total = len(plan["items"])
            for i, it in enumerate(plan["items"], 1):
                ref = it["refcode"]
                d = ref_to_dir.get(ref) or Path(it["dir"])
                tag = f"[{i}/{total}]"

                # 实时判幂等：上次已判定过的（完成／内容重复／无影像）直接跳过，
                # 否则看目录里能否认出该 refcode
                is_flat = bool(it.get("flat"))
                prev_state = ((mf.data.get("items") or {}).get(ref) or {}).get("state")
                if prev_state in ("done", "dup", "no_pdf"):
                    stats["skipped"] += 1
                    print(f"{tag} {it['dir_name'][:36]}  上次已处理（{prev_state}），跳过")
                    continue
                already = d.is_dir() and (
                    ref in dir_refcodes(d, plan["meta_name"], not is_flat)
                )
                if already:
                    stats["skipped"] += 1
                    print(f"{tag} {it['dir_name'][:36]}  已经有了，跳过")
                    continue

                try:
                    viewer = it.get("viewer_url")

                    if plan.get("meta_only"):
                        if not d.is_dir():
                            d.mkdir(parents=True, exist_ok=True)
                            stats["dirs"] += 1
                        meta_path = d / plan["meta_name"]
                        chars = write_meta_md(client, ref, meta_path)
                        mf.mark_item(ref, fond=plan["fond"], dir=str(d),
                                     title_raw=it["title"], state="meta")
                        print(f"{tag} {it['dir_name'][:36]}  仅著录 {chars} 字")
                        continue

                    viewer_page = viewer_target(ref, viewer)
                    all_e = parse_viewer(client.text(viewer_page))
                    pdfs = [e for e in all_e if e.kind == "pdf" and e.path]
                    canv = [e for e in all_e if e.kind == "iiifcanvas" and e.path]

                    if not pdfs and not canv:
                        stats["no_pdf"].append((ref, it["title"]))
                        mf.mark_item(ref, fond=plan["fond"], dir=str(d), state="no_pdf")
                        print(f"{tag} {it['dir_name'][:36]}  没有影像，跳过")
                        continue

                    # 内容去重：不同 refcode 指向同一份影像时只下一次
                    sig = pdfs[0].path if pdfs else canv[0].path.rsplit("/iiif/", 1)[0]
                    if sig in seen_content:
                        stats["dups"] += 1
                        mf.mark_item(ref, fond=plan["fond"], dir=str(d), state="dup",
                                     dup_of=str(seen_content[sig]))
                        print(f"{tag} {it['dir_name'][:36]}  与已下内容相同，跳过")
                        continue

                    # 确认有东西可下、且不是重复内容，才真正建目录
                    if not d.is_dir():
                        d.mkdir(parents=True, exist_ok=True)
                        stats["dirs"] += 1

                    wanted = it.get("pdf_name") or f"{it['dir_name']}.pdf"
                    if pdfs:
                        pdf_path, official, size, new = fetch_pdf(
                            client, pdfs[0], d,
                            viewer_url=viewer or "", refcode=ref, key=ref,
                        )
                    else:
                        label = it["dir_name"][:30]

                        def _prog(i, n, _tag=tag, _label=label):
                            print(f"{_tag} {_label}  第 {i}/{n} 页", end="\r", flush=True)

                        pdf_path, official, size, new = fetch_canvas_pdf(
                            client, canv, d, origin=origin_of(viewer_page),
                            official=wanted, progress=_prog,
                        )
                        print(" " * 60, end="\r")
                    seen_content[sig] = pdf_path

                    pdf_name = it.get("pdf_name") or f"{it['dir_name']}.pdf"
                    target = d / pdf_name
                    if pdf_path != target:
                        if target.exists():
                            if target.stat().st_size == size:
                                pdf_path.unlink(missing_ok=True)   # 同内容，保留已有
                            else:
                                # 内容不同：绝不静默覆盖，改名另存并告警
                                alt = _unique_path(target)
                                pdf_path.rename(alt)
                                print(f"{tag} {it['dir_name'][:30]}  已有同名 PDF 且内容不同，"
                                      f"另存为「{alt.name}」")
                                target = alt
                        else:
                            pdf_path.rename(target)
                    stats["pdf"] += 1
                    if new:
                        stats["downloaded"] += 1

                    meta_path = d / plan["meta_name"]
                    chars = write_meta_md(client, ref, meta_path)
                    print(f"{tag} {it['dir_name'][:36]}  {size // 1024} KB ✓  目錄 {chars} 字")

                    mf.mark_item(ref, fond=plan["fond"], dir=str(d), pdf=str(target),
                                 official=official, pdf_bytes=size, pages=it.get("pages"),
                                 meta=str(meta_path), title_raw=it["title"], state="done")
                except RateLimited:
                    raise
                except Exception as exc:                    # noqa: BLE001
                    stats["failed"].append((ref, it["title"], str(exc)[:80]))
                    mf.mark_item(ref, fond=plan["fond"], state="failed", error=str(exc)[:200])
                    print(f"{tag} {it['dir_name'][:36]}  失败：{str(exc)[:60]}")
    except AlreadyRunning as exc:
        print(str(exc))
        return 3

    elapsed = time.monotonic() - t0
    stats["elapsed"] = f"{int(elapsed // 60)} 分 {int(elapsed % 60)} 秒" if elapsed >= 60 else f"{int(elapsed)} 秒"
    print()
    print(report.render_run(stats))
    return 0 if not stats["failed"] else 1


# ── rename-pdfs ─────────────────────────────────────────
META_FILES = ("目錄.md", "目录.md", "目錄詳細情報.md")


def _find_entry_dirs(root: Path):
    for d in sorted(root.rglob("*")):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if any((d / n).is_file() for n in META_FILES):
            yield d


def _find_profile_for_book(book: Path):
    """从 book 上层的 .jacar/plan-*.json 反查 fond，取对应 profile。"""
    for parent in book.parents:
        jd = parent / ".jacar"
        if not jd.is_dir():
            continue
        for pf in jd.glob("plan-*.json"):
            try:
                pj = json.loads(pf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if Path(pj.get("book_dir", "")).resolve() == book:
                return pj.get("fond", ""), load_profile(DEFAULT_PROFILES, pj.get("fond", ""))
    return "", {}


def cmd_rename_pdfs(args) -> int:
    book = Path(args.book).expanduser().resolve()
    if not book.is_dir():
        raise SystemExit(f"目录不存在：{book}")

    fond, profile = _find_profile_for_book(book)
    if fond:
        print(f"按 {fond} 的 profile 处理（tail_rule={profile.get('tail_rule', False)}）")
    else:
        print("未找到对应的 profile，按默认规则处理")

    todo = []
    for d in _find_entry_dirs(book):
        meta = next((d / n for n in META_FILES if (d / n).is_file()), None)
        pdfs = sorted(p for p in d.glob("*.pdf"))
        if not meta or not pdfs:
            continue
        txt = meta.read_text(encoding="utf-8", errors="replace")
        mt = re.search(r"件名標題\s*\n+\s*(.+)", txt)
        mr = re.search(r"レファレンスコード[\s\S]{0,60}?([A-Z]\d{11})", txt)
        if not (mt and mr):
            continue
        new = sanitize(compose_title_body(
            mt.group(1).strip(),
            mode=profile.get("numbering", "append"),
            tail_rule=bool(profile.get("tail_rule", False)),
            zero_prefix=bool(profile.get("zero_prefix", True)),
        )) + ".pdf"
        if new == ".pdf":
            new = f"{mr.group(1)}.pdf"
        new, _ = fit_name(new, 240)
        if len(pdfs) > 1:
            print(f"  跳过（目录内有 {len(pdfs)} 个 PDF）：{d.name[:40]}")
            continue
        old = pdfs[0]
        if old.name == new:
            continue
        todo.append((d, old, new))

    if not todo:
        print("\n没有需要改名的 PDF。")
        return 0

    print(f"\n{'将' if not args.confirm else ''}改名 {len(todo)} 个：\n")
    for d, old, new in todo:
        print(f"  目录：{d.name[:50]}")
        print(f"  旧名：{old.name}")
        print(f"  新名：{new}")
        if args.confirm:
            target = d / new
            if target.exists():
                print("  ! 目标已存在，跳过")
                continue
            old.rename(target)
            print("  ✓ 已改名")
        print()

    if not args.confirm:
        print("这是预演，什么都没动。确认无误就加 --confirm 执行。")
    else:
        print(f"完成：改名 {len(todo)} 个")
    return 0


# ── verify ──────────────────────────────────────────────
def cmd_verify(args) -> int:
    if not args.base:
        raise SystemExit("没有指定 --base，本机也还没存默认值（jacar.py config --base …）。")
    base = Path(args.base).expanduser().resolve()
    if not base.is_dir():
        raise SystemExit(f"目录不存在：{base}")

    items = pdf = meta = empty = junk = 0
    for d in base.rglob("*"):
        if not d.is_dir() or d.name.startswith(".") or ".jacar" in d.parts:
            continue
        files = [p for p in d.iterdir() if p.is_file()]
        pdfs = [p for p in files if p.suffix.lower() == ".pdf"]
        metasf = [p for p in files if p.name in ("目錄.md", "目录.md", "目錄詳細情報.md")]
        if pdfs or metasf:
            items += 1
            pdf += bool(pdfs)
            meta += bool(metasf)
        elif not files:
            empty += 1
    junk = sum(1 for _ in base.rglob(".DS_Store"))

    print(report.render_verify({"items": items, "pdf": pdf, "meta": meta,
                                "empty": empty, "junk": junk}))
    if args.regress:
        print("\n—— 附带跑一次命名回归 ——")
        import subprocess
        cmd = [sys.executable, str(Path(__file__).with_name("regress.py")), "--base", str(base)]
        subprocess.run(cmd, check=False)
    return 0


# ── 本机配置 ────────────────────────────────────────────
CONFIG_DIR = Path.home() / ".jacar"
CONFIG_PATH = CONFIG_DIR / "config.json"

CONFIG_KEYS = {
    "root": "史料库最外层目录（自动定位的起点）",
    "base": "固定件名级目录（设了就不自动定位，一般留空）",
    "oldstyle_item_names": "新建件名目录时转成旧字体（与库里既有命名一致）",
    "delay": "请求间隔秒数",
    "csv_name": "材料清单文件名",
    "meta_name": "目錄文件名",
    "pdf_name": "PDF 命名方式：body=标题正文 / dir=与文件夹同名",
    "max_name_bytes": "单个名字字节上限",
    "book_dir": "固定的簿冊目录（可空，空则按标题自动推导）",
}


def load_config() -> dict:
    if not CONFIG_PATH.is_file():
        return {}
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def cmd_config(args) -> int:
    cfg = load_config()

    if args.reset:
        if CONFIG_PATH.is_file():
            CONFIG_PATH.unlink()
        print("已清除本机配置，之后需要每次传参数。")
        return 0

    if getattr(args, "unset", None):
        key = args.unset
        if key in cfg:
            cfg.pop(key)
            save_config(cfg)
            print(f"已从配置里删掉 {key}。")
        else:
            print(f"配置里没有 {key}。")
        return 0

    changed = False
    # root 指向的目录若还不存在就建出来，免得配好了跑 plan 又说不存在
    if getattr(args, "root", None):
        rp = Path(args.root).expanduser()
        if not rp.is_dir():
            rp.mkdir(parents=True, exist_ok=True)
            print(f"目录不存在，已创建：{rp.resolve()}")
        args.root = str(rp.resolve())

    for key in CONFIG_KEYS:
        val = getattr(args, key, None)
        if val is not None:
            cfg[key] = val
            changed = True
    if changed:
        # 首次保存时把其余默认值一并写入，方便查看和逐项修改
        for k, v in {
            "csv_name": DEFAULT_CSV,
            "meta_name": DEFAULT_META,
            "pdf_name": "body",
            "max_name_bytes": 240,
            "delay": 3.0,
        }.items():
            cfg.setdefault(k, v)
        save_config(cfg)

    if not cfg:
        print("还没存任何设置。可以这样设一次：\n")
        print('  jacar.py config --base "<簿冊所在的「件名」级目录>" --delay 2')
        return 0

    print(("已保存。\n\n" if changed else "") + f"配置文件：{CONFIG_PATH}\n")
    for k, desc in CONFIG_KEYS.items():
        if k in cfg:
            print(f"  {k:16s} = {cfg[k]}")
            print(f"  {'':16s}   {desc}")
    if cfg.get("root") and cfg.get("base"):
        print("\n注意：`base` 在的话会跳过自动定位；想用 root 自动找位置就 "
              "`config --unset base`。")
    return 0


# ── CLI ─────────────────────────────────────────────────
def main() -> int:
    cfg = load_config()

    ap = argparse.ArgumentParser(prog="jacar.py", description="JACAR 史料批量下载")
    ap.add_argument("--delay", type=float, default=float(cfg.get("delay", 3.0)),
                    help=f"每次请求间隔秒数，默认 {cfg.get('delay', 3.0)}")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=60)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="体检：一条链路通不通")
    p.add_argument("target")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("locate", help="只看会自动定位到哪，不写任何文件")
    p.add_argument("target")
    p.add_argument("--root", default=None, help="史料库最外层目录，覆盖配置")
    p.set_defaults(func=cmd_locate)

    p = sub.add_parser("plan", help="干跑：只算不动手，出清单")
    p.add_argument("target")
    p.add_argument("--base", default=None,
                   help="件名级目录；不传则按库根目录自动定位")
    p.add_argument("--root", default=None, help="史料库最外层目录，覆盖配置")
    p.add_argument("--create-missing", action="store_true",
                   help="（已弃用，保留兼容）现在由 --layers 决定是否新建及建几层")
    p.add_argument("--accept", action="store_true",
                   help="自动定位与階層有出入时，仍按定位结果继续")
    p.add_argument("--only-item", action="store_true",
                   help="给的是单件时，只下这一件")
    p.add_argument("--whole-book", action="store_true",
                   help="给的是单件时，下它所属的整冊")
    p.add_argument("--layers", default=None, metavar="full|N|book",
                   help="新建时往上建几层：full 全部 / book 只建簿冊 / N 建到第 N 级")
    p.add_argument("--book", default=None, metavar="编号",
                   help="直接指定簿冊编号，跳过从件名推断")
    p.add_argument("--meta-only", action="store_true",
                   help="只写目錄.md 与清单，不下载 PDF")
    p.add_argument("--book-dir", default=cfg.get("book_dir"),
                   help="直接指定簿冊目录，覆盖自动推导")
    p.add_argument("--csv-name", default=cfg.get("csv_name", DEFAULT_CSV))
    p.add_argument("--meta-name", default=cfg.get("meta_name", DEFAULT_META))
    p.add_argument("--max-name-bytes", type=int,
                   default=int(cfg.get("max_name_bytes", 240)))
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--profiles", default=None)
    p.add_argument("--pdf-name", choices=["body", "dir"],
                   default=cfg.get("pdf_name", "body"),
                   help="PDF 文件名：body=标题正文（默认），dir=与文件夹同名")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("rename-pdfs", help="把已下载的 PDF 改成标题正文命名")
    p.add_argument("--book", required=True, help="簿冊目录（其下逐条递归）")
    p.add_argument("--confirm", action="store_true", help="真的执行，否则只预演")
    p.set_defaults(func=cmd_rename_pdfs)

    p = sub.add_parser("run", help="照单执行")
    p.add_argument("--plan", required=True)
    p.add_argument("--confirm", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("verify", help="只读检查既有库")
    p.add_argument("--base", default=cfg.get("base"))
    p.add_argument("--regress", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("config", help="查看或修改本机默认设置")
    p.add_argument("--root", default=None, help="史料库最外层目录")
    p.add_argument("--base", default=None)
    p.add_argument("--delay", type=float, default=None)
    p.add_argument("--csv-name", default=None)
    p.add_argument("--meta-name", default=None)
    p.add_argument("--pdf-name", choices=["body", "dir"], default=None)
    p.add_argument("--max-name-bytes", type=int, default=None)
    p.add_argument("--book-dir", default=None)
    p.add_argument("--oldstyle-item-names", action="store_true", default=None,
                   help="新建件名目录时转成旧字体")
    p.add_argument("--unset", default=None, metavar="键名", help="删除某一项设置")
    p.add_argument("--reset", action="store_true", help="清除全部设置")
    p.set_defaults(func=cmd_config)

    args = ap.parse_args()
    try:
        return args.func(args)
    except RateLimited as exc:
        print(f"\n站点限流，已停止：{exc}")
        return 4
    except KeyboardInterrupt:
        print("\n已中断。重跑同一命令会接着做，已完成的不会重下。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
