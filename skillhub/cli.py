"""Command-line interface for local-skillhub."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from skillhub import __version__
from skillhub.config import get_manifest_path, load_manifest, resolve_skills_root, save_manifest
from skillhub.db import (
    compute_stats,
    get_indexed_skill,
    list_indexed_skills,
    open_db,
    rebuild_index,
)
from skillhub.lifecycle import check_updates, install_skill, remove_skill, rollback_skill, update_skills
from skillhub.mcp_server import run_stdio_server
from skillhub.parser import scan_all_skills
from skillhub.search import search_skills
from skillhub.sync import sync_all


def _reindex(skills_root: Path) -> tuple[dict[str, Any], list[Any]]:
    manifest = load_manifest(skills_root)
    records = scan_all_skills(skills_root, manifest)
    conn = open_db(skills_root)
    try:
        rebuild_index(conn, records)
    finally:
        conn.close()
    return manifest, records


def _cmd_init(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    manifest_path = get_manifest_path(root)
    if manifest_path.exists() and not args.force:
        print(f"已存在清单文件: {manifest_path}（如需重置请加 --force）")
        return 0
    manifest = load_manifest(root)
    save_manifest(root, manifest)
    _, records = _reindex(root)
    print(f"已初始化 {manifest_path}，并索引 {len(records)} 个技能。")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    _, records = _reindex(root)
    if args.json:
        print(json.dumps([r.__dict__ for r in records], ensure_ascii=False, indent=2))
        return 0
    print(f"事实源: {root}")
    print(f"已索引技能数: {len(records)}")
    for r in records:
        ver = f" v{r.version}" if r.version else ""
        status_tag = "" if r.status == "ok" else f" [{r.status}]"
        print(f"  - {r.name}{ver} ({r.tier}/{r.source_type}){status_tag}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    conn = open_db(root)
    try:
        items = list_indexed_skills(conn, tier=args.tier, agent=args.agent, category=args.category)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("暂无已索引技能（请先运行 `skillhub scan`）。")
        return 0
    for i in items:
        desc = (i["description"] or "—").replace("\n", " ")
        if len(desc) > 72:
            desc = desc[:69] + "..."
        print(f"{i['name']:<28} {i['tier']:<7} {i['status']:<18} {desc}")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    conn = open_db(root)
    try:
        hits = search_skills(conn, query=args.query, agent=args.agent, limit=args.limit)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0
    if not hits:
        print(f"未找到与 {args.query!r} 匹配的技能。")
        return 0
    for idx, h in enumerate(hits, 1):
        desc = (h["description"] or "—").replace("\n", " ")
        if len(desc) > 80:
            desc = desc[:77] + "..."
        print(f"{idx}. {h['name']} (score={h['score']}) — {desc}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    conn = open_db(root)
    try:
        item = get_indexed_skill(conn, args.name)
    finally:
        conn.close()
    if not item:
        print(f"未找到技能: {args.name}", file=sys.stderr)
        return 1
    print(f"# {item['name']} ({item['tier']} / {item['source_type']})")
    print(f"Path: {item['path']}")
    skill_md = Path(item["skill_md_path"])
    if skill_md.is_file():
        print()
        print(skill_md.read_text(encoding="utf-8", errors="replace"))
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    manifest, records = _reindex(root)
    report = sync_all(
        skills_root=root,
        manifest=manifest,
        records=records,
        dry_run=args.dry_run,
        write_skills_md=args.write_skills_md,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    mode = "[DRY-RUN] " if args.dry_run else ""
    print(f"{mode}已索引 {len(records)} 个技能，全局指令同步结果：")
    for item in report["instructions"]:
        print(f"  - {item['agent']:<15} {item['action']:<18} {item['path']}")
    if report["symlinks"]:
        print("Pinned 软链同步：")
        for s in report["symlinks"]:
            print(f"  - {s['agent']:<15} {s['skill']:<24} {s['action']}")
    if report["skills_md"]:
        print(f"SKILLS.md: {report['skills_md']}")
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    entry = install_skill(
        skills_root=root,
        source=args.source,
        name=args.name,
        subdir=args.subdir,
        ref=args.ref,
        tier=args.tier,
        force=args.force,
    )
    _reindex(root)
    print(f"已安装技能 {entry['name']} ({entry['source_type']}) 并重建索引。")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    res = remove_skill(root, args.name)
    _reindex(root)
    print(f"已移除技能 {res['name']} 并重建索引。")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    results = check_updates(root, name=args.name)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    if not results:
        print("当前没有 Git 托管的上游技能。")
        return 0
    for r in results:
        if r["status"] == "error":
            print(f"  - {r['name']}: ERROR ({r['error']})")
        else:
            print(f"  - {r['name']}: {r['status']} (local={r['local_commit']} remote={r['remote_commit']})")
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    results = update_skills(root, name=args.name)
    _reindex(root)
    if not results:
        print("没有可更新的 Git 托管技能。")
        return 0
    for r in results:
        tag = "已更新" if r["changed"] else "已是最新"
        print(f"  - {r['name']}: {tag} ({r['old_commit']} -> {r['new_commit']})")
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    res = rollback_skill(root, args.name)
    _reindex(root)
    print(f"已回滚 {res['name']} 至 {res['rolled_back_to']} 并重建索引。")
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    conn = open_db(root)
    try:
        stats = compute_stats(conn, days=args.days, unused_days=args.unused_days)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    print(f"统计周期: 近 {stats['window_days']} 天 | 已索引技能: {stats['total_indexed_skills']}")
    print(f"检索次数: {stats['searches']} | 加载次数: {stats['loads']}")
    if stats["top_loaded"]:
        print("高频加载:")
        for t in stats["top_loaded"][:10]:
            print(f"  - {t['name']}: {t['loads']} 次")
    if stats["recalled_never_loaded"]:
        print("召回但从未加载（建议检查 description）:")
        for r in stats["recalled_never_loaded"]:
            print(f"  - {r['name']}: 召回 {r['recalled']} 次 / 加载 0 次")
    print(f"近 {stats['unused_window_days']} 天零加载 ({len(stats['unused_skills'])} 个):")
    if stats["unused_skills"]:
        print("  " + ", ".join(stats["unused_skills"]))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    return run_stdio_server(skills_root=root)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skillhub", description="local-skillhub: 跨 Agent 本地技能中枢")
    p.add_argument("--root", help="覆盖事实源目录（默认 ~/.agents/skills）")
    p.add_argument("--version", action="version", version=f"local-skillhub {__version__}")

    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="初始化 skillhub.json 并建立索引")
    sp.add_argument("--force", action="store_true", help="强制覆盖已有 skillhub.json")
    sp.set_defaults(func=_cmd_init)

    sp = sub.add_parser("scan", help="扫描事实源与外部技能并重建索引")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_scan)

    sp = sub.add_parser("list", help="列出已索引技能")
    sp.add_argument("--tier", choices=["pinned", "routed"])
    sp.add_argument("--agent", default="all")
    sp.add_argument("--category")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_list)

    sp = sub.add_parser("search", help="中英文混合检索技能")
    sp.add_argument("query")
    sp.add_argument("--agent", default="unknown")
    sp.add_argument("--limit", type=int, default=5)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_search)

    sp = sub.add_parser("show", help="查看指定技能详情与 SKILL.md")
    sp.add_argument("name")
    sp.set_defaults(func=_cmd_show)

    sp = sub.add_parser("sync", help="同步路由协议到 6 个 Agent 全局指令")
    sp.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入文件")
    sp.add_argument("--write-skills-md", action="store_true", help="同时覆盖生成 SKILLS.md")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_sync)

    sp = sub.add_parser("install", help="从 Git URL 或本地目录安装技能")
    sp.add_argument("source")
    sp.add_argument("--name")
    sp.add_argument("--subdir")
    sp.add_argument("--ref")
    sp.add_argument("--tier", choices=["routed", "pinned"], default="routed")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=_cmd_install)

    sp = sub.add_parser("remove", help="移除托管技能或取消外部技能注册")
    sp.add_argument("name")
    sp.set_defaults(func=_cmd_remove)

    sp = sub.add_parser("check", help="检查上游 Git 技能更新")
    sp.add_argument("name", nargs="?")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_check)

    sp = sub.add_parser("update", help="更新上游 Git 技能")
    sp.add_argument("name", nargs="?")
    sp.set_defaults(func=_cmd_update)

    sp = sub.add_parser("rollback", help="将 Git 技能回滚到上一提交")
    sp.add_argument("name")
    sp.set_defaults(func=_cmd_rollback)

    sp = sub.add_parser("stats", help="查看调用统计与闲置技能")
    sp.add_argument("--days", type=int, default=30)
    sp.add_argument("--unused-days", type=int, default=30)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_stats)

    sp = sub.add_parser("mcp", help="启动 stdio MCP 服务端")
    sp.set_defaults(func=_cmd_mcp)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
