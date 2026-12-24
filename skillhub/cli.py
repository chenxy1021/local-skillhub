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
    count_cached_mcp_tools,
    get_indexed_skill,
    list_indexed_skills,
    open_db,
    rebuild_index,
)
from skillhub.doctor import preview_scan_diff, run_doctor, set_skills_enabled, update_skill_tags
from skillhub.lifecycle import check_updates, install_skill, remove_skill, rollback_skill, update_skills
from skillhub.mcp_server import SkillHubMCPServer, run_stdio_server
from skillhub.mcp_sync import add_mcp_server, remove_mcp_server, sync_mcp_all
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
    if args.dry_run:
        diff = preview_scan_diff(root)
        if args.json:
            print(json.dumps(diff, ensure_ascii=False, indent=2))
            return 0
        print(f"[DRY-RUN] 事实源: {root}")
        print(
            f"磁盘扫描: {diff['scanned_count']} | 当前索引: {diff['indexed_count']} "
            f"| 新增: {len(diff['added'])} | 变更: {len(diff['modified'])} | 移除: {len(diff['removed'])}"
        )
        if diff["added"]:
            print("  + 新增: " + ", ".join(diff["added"][:20]) + (" ..." if len(diff["added"]) > 20 else ""))
        if diff["modified"]:
            for m in diff["modified"][:20]:
                print(f"  ~ 变更: {m['name']} ({', '.join(m['fields'])})")
        if diff["removed"]:
            print("  - 移除: " + ", ".join(diff["removed"][:20]) + (" ..." if len(diff["removed"]) > 20 else ""))
        if not diff["has_changes"]:
            print("  索引与磁盘一致，无需写入。")
        return 0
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
        items = list_indexed_skills(
            conn,
            tier=args.tier,
            agent=args.agent,
            category=args.category,
            include_disabled=args.include_disabled,
        )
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
        state = i["status"] if i.get("enabled", True) else "disabled"
        print(f"{i['name']:<28} {i['tier']:<7} {state:<18} {desc}")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    effective_cwd = None if args.no_context else (args.cwd or str(Path.cwd()))
    conn = open_db(root)
    try:
        hits = search_skills(
            conn,
            query=args.query,
            agent=args.agent,
            limit=args.limit,
            include_disabled=args.include_disabled,
            cwd=effective_cwd,
        )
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
        disabled_tag = " [disabled]" if not h.get("enabled", True) else ""
        print(f"{idx}. {h['name']}{disabled_tag} (score={h['score']}) — {desc}")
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
    print(f"检索次数: {stats['searches']} | 加载次数: {stats['loads']} | 网关 MCP 调用: {stats.get('mcp_calls', 0)}")
    if stats["top_loaded"]:
        print("高频加载:")
        for t in stats["top_loaded"][:10]:
            print(f"  - {t['name']}: {t['loads']} 次")
    if stats.get("top_mcp_tools"):
        print("高频网关 MCP 工具:")
        for m in stats["top_mcp_tools"][:10]:
            print(f"  - {m['name']}: {m['calls']} 次")
    if stats["recalled_never_loaded"]:
        print("召回但从未加载（建议检查 description）:")
        for r in stats["recalled_never_loaded"]:
            print(f"  - {r['name']}: 召回 {r['recalled']} 次 / 加载 0 次")
    print(f"近 {stats['unused_window_days']} 天零加载 ({len(stats['unused_skills'])} 个):")
    if stats["unused_skills"]:
        print("  " + ", ".join(stats["unused_skills"]))
    return 0


def _parse_csv_tags(raw_values: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in raw_values or []:
        for part in raw.split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out


def _cmd_tag(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    tags = _parse_csv_tags(args.tags) if args.tags is not None else None
    add_tags = _parse_csv_tags(args.add_tags) if args.add_tags else None
    remove_tags = _parse_csv_tags(args.remove_tags) if args.remove_tags else None
    res = update_skill_tags(
        root,
        args.name,
        category=args.category,
        tags=tags,
        add_tags=add_tags,
        remove_tags=remove_tags,
        clear_tags=args.clear_tags,
    )
    _reindex(root)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(f"已更新 {res['name']}: category={res['category']}, tags={res['tags']}")
    return 0


def _cmd_set_enabled(args: argparse.Namespace, *, enabled: bool) -> int:
    root = resolve_skills_root(args.root)
    res = set_skills_enabled(root, args.patterns, enabled=enabled)
    if res["matched"]:
        _reindex(root)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["matched"] else 1
    verb = "已启用" if enabled else "已禁用"
    if res["matched"]:
        print(f"{verb} {len(res['matched'])} 个技能: {', '.join(res['matched'][:20])}" + (" ..." if len(res["matched"]) > 20 else ""))
    if res["unmatched_patterns"]:
        print(f"未匹配模式: {', '.join(res['unmatched_patterns'])}", file=sys.stderr)
    return 0 if res["matched"] else 1


def _cmd_disable(args: argparse.Namespace) -> int:
    return _cmd_set_enabled(args, enabled=False)


def _cmd_enable(args: argparse.Namespace) -> int:
    return _cmd_set_enabled(args, enabled=True)


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    report = run_doctor(
        root,
        days=args.days,
        recall_threshold=args.recall_threshold,
        check_mcp=args.check_mcp,
        fix=args.fix,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print(f"事实源: {report['skills_root']}")
    print(
        f"技能总数: {report['total_skills']} | 启用: {report['enabled_skills']} "
        f"| 禁用: {len(report['disabled_skills'])} | 近 {report['window_days']} 天零加载(启用): {report['unused_enabled_count']}"
    )
    if report.get("fix_actions"):
        print("已自动修复:")
        for act in report["fix_actions"]:
            print(f"  + {act}")
    if report.get("index_stale"):
        d = report["index_diff"]
        print(
            f"索引滞后: +{len(d['added'])} / ~{len(d['modified'])} / -{len(d['removed'])} "
            "(运行 `skillhub doctor --fix` 或 `skillhub scan` 刷新)"
        )
    if report["status_issues"]:
        print(f"异常状态 ({len(report['status_issues'])} 个):")
        for item in report["status_issues"][:20]:
            print(f"  - {item['name']} [{item['status']}] ({item['path']})")
    if report["missing_tags"]:
        sample = ", ".join(report["missing_tags"][:15])
        more = f" ... 等共 {len(report['missing_tags'])} 个" if len(report["missing_tags"]) > 15 else ""
        print(f"缺少 tags ({len(report['missing_tags'])} 个): {sample}{more}")
    if report["missing_cjk_tags"]:
        sample = ", ".join(report["missing_cjk_tags"][:15])
        more = f" ... 等共 {len(report['missing_cjk_tags'])} 个" if len(report["missing_cjk_tags"]) > 15 else ""
        print(f"缺少中文 tags ({len(report['missing_cjk_tags'])} 个): {sample}{more}")
    if report["missing_category"]:
        print(f"缺少 category ({len(report['missing_category'])} 个)")
    if report["noisy_skills"]:
        print(f"高召回零加载噪声 (召回 >= {report['recall_threshold']} 次):")
        for item in report["noisy_skills"][:15]:
            print(f"  - {item['name']}: 召回 {item['recalled']} 次 / 加载 0 次")
    if report["mcp_servers"]:
        mode = "实时握手" if report["mcp_checked_live"] else "缓存状态"
        print(f"上游 MCP 网关 ({mode}):")
        for srv in report["mcp_servers"]:
            st = "enabled" if srv["enabled"] else "disabled"
            extra = f" [ERROR: {srv['error']}]" if srv.get("error") else (" [需 mcp-refresh]" if srv["needs_refresh"] else "")
            print(f"  - {srv['name']} ({srv['transport']}/{st}): {srv['cached_tools']} 个缓存工具{extra}")
    if report.get("manual_actions_required"):
        print("建议手工处理的异常项（不会自动删除文件）:")
        for cmd in report["manual_actions_required"][:10]:
            print(f"  $ {cmd}")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    return run_stdio_server(skills_root=root)


def _cmd_mcp_list(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    manifest = load_manifest(root)
    servers = manifest.get("mcp_servers", {})
    if args.json:
        print(json.dumps(servers, ensure_ascii=False, indent=2))
        return 0
    if not servers:
        print("尚未登记托管的 MCP 服务（使用 `skillhub mcp-add` 添加）。")
        return 0
    for name, cfg in sorted(servers.items()):
        target = cfg.get("url") or f"{cfg.get('command', '')} {' '.join(cfg.get('args', []))}".strip()
        agents = ",".join(cfg.get("agents") or ["all"])
        state = "enabled" if cfg.get("enabled", True) else "disabled"
        print(f"{name:<22} {cfg.get('transport', 'stdio'):<6} {state:<8} [{agents}] {target}")
    return 0


def _cmd_mcp_add(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    env_map: dict[str, str] = {}
    for item in args.env or []:
        if "=" not in item:
            raise ValueError(f"--env 参数格式应为 KEY=VALUE，收到: {item!r}")
        k, v = item.split("=", 1)
        env_map[k] = v
    header_map: dict[str, str] = {}
    for item in args.header or []:
        if ":" not in item:
            raise ValueError(f"--header 参数格式应为 Key:Value，收到: {item!r}")
        k, v = item.split(":", 1)
        header_map[k.strip()] = v.strip()
    agents = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else ["all"]
    entry = add_mcp_server(
        skills_root=root,
        name=args.name,
        url=args.url,
        command=args.command,
        args=args.arg or [],
        cwd=args.cwd,
        env=env_map or None,
        env_vars=args.env_var or None,
        headers=header_map or None,
        startup_timeout=args.startup_timeout,
        tool_timeout=args.tool_timeout,
        agents=agents,
        enabled=not args.disabled,
    )
    print(f"已登记 MCP 服务 {entry['name']} ({entry['transport']})，运行 `skillhub mcp-refresh {entry['name']}` 预热网关缓存（或 `skillhub sync-mcp --dry-run` 预览分发）。")
    return 0


def _cmd_mcp_remove(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    removed = remove_mcp_server(root, args.name)
    print(f"已从清单移除 MCP 服务 {removed['name']}。")
    return 0


def _cmd_mcp_refresh(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    server = SkillHubMCPServer(skills_root=root)
    try:
        allowed = server._get_allowed_mcp_servers("all")
        if args.name:
            if args.name not in allowed:
                raise ValueError(f"未找到已启用的 MCP 服务: {args.name}")
            targets = {args.name: allowed[args.name]}
        else:
            targets = allowed
        if not targets:
            print("尚未登记已启用的 MCP 服务。")
            return 0
        errors = server.refresh_mcp_catalog(targets, force=True)
        counts = count_cached_mcp_tools(server.conn)
    finally:
        server.close()
    summary = {
        name: {"cached_tools": counts.get(name, 0), "error": errors.get(name)}
        for name in sorted(targets.keys())
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 1 if errors else 0
    for name, info in summary.items():
        if info["error"]:
            print(f"  - {name}: ERROR ({info['error']})")
        else:
            print(f"  - {name}: 已缓存 {info['cached_tools']} 个工具")
    return 1 if errors else 0


def _cmd_sync_mcp(args: argparse.Namespace) -> int:
    root = resolve_skills_root(args.root)
    report = sync_mcp_all(root, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    mode = "[DRY-RUN] " if args.dry_run else ""
    print(f"{mode}托管 MCP 数量: {report['servers_count']}，各客户端同步结果：")
    for item in report["clients"]:
        extra = ""
        if item.get("changes"):
            extra = f" ({', '.join(item['changes'])})"
        elif item.get("applied"):
            extra = f" ({', '.join(item['applied'])})"
        if item.get("skipped_existing_manual"):
            extra += f" [保留手工项: {', '.join(item['skipped_existing_manual'])}]"
        if item.get("error"):
            extra += f" [error: {item['error']}]"
        print(f"  - {item['client']:<12} {item['action']:<20} {item['path']}{extra}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skillhub", description="local-skillhub: 跨 Agent 本地技能中枢")
    p.add_argument("--root", help="覆盖事实源目录（默认 ~/.agents/skills）")
    p.add_argument("--version", action="version", version=f"local-skillhub {__version__}")

    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="初始化 skillhub.json 并建立索引")
    sp.add_argument("--force", action="store_true", help="强制覆盖已有 skillhub.json")
    sp.set_defaults(func=_cmd_init)

    sp = sub.add_parser("scan", help="扫描事实源与外部技能并重建索引")
    sp.add_argument("--dry-run", action="store_true", help="仅预览索引变更，不写入 SQLite")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_scan)

    sp = sub.add_parser("list", help="列出已索引技能")
    sp.add_argument("--tier", choices=["pinned", "routed"])
    sp.add_argument("--agent", default="all")
    sp.add_argument("--category")
    sp.add_argument("--include-disabled", "--all", dest="include_disabled", action="store_true", help="包含已禁用技能")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_list)

    sp = sub.add_parser("search", help="中英文混合检索技能")
    sp.add_argument("query")
    sp.add_argument("--agent", default="unknown")
    sp.add_argument("--limit", type=int, default=5)
    sp.add_argument("--cwd", help="指定项目目录以启用场景适用性匹配（默认当前目录）")
    sp.add_argument("--no-context", action="store_true", help="禁用项目上下文场景过滤")
    sp.add_argument("--include-disabled", action="store_true", help="包含已禁用技能")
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

    sp = sub.add_parser("doctor", help="巡检技能库健康状态、缺失标签、噪声召回与 MCP 网关")
    sp.add_argument("--days", type=int, default=30)
    sp.add_argument("--recall-threshold", type=int, default=3)
    sp.add_argument("--check-mcp", action="store_true", help="实时握手检测所有已启用的上游 MCP 服务")
    sp.add_argument("--fix", action="store_true", help="执行安全自动修复（重建滞后索引，配合 --check-mcp 刷新缓存）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_doctor)

    sp = sub.add_parser("tag", help="修改技能的 category 与 tags 并重建索引")
    sp.add_argument("name")
    sp.add_argument("--category", help="设置分类")
    sp.add_argument("--tags", action="append", help="覆盖设置标签（逗号分隔，可重复）")
    sp.add_argument("--add-tags", action="append", help="追加标签（逗号分隔，可重复）")
    sp.add_argument("--remove-tags", action="append", help="移除标签（逗号分隔，可重复）")
    sp.add_argument("--clear-tags", action="store_true", help="清空全部标签")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_tag)

    sp = sub.add_parser("disable", help="软禁用技能（支持精确名或通配符，退出默认检索）")
    sp.add_argument("patterns", nargs="+")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_disable)

    sp = sub.add_parser("enable", help="重新启用已禁用的技能（支持精确名或通配符）")
    sp.add_argument("patterns", nargs="+")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_enable)

    sp = sub.add_parser("mcp", help="启动 stdio MCP 服务端")
    sp.set_defaults(func=_cmd_mcp)

    sp = sub.add_parser("mcp-list", help="列出 skillhub.json 中托管的 MCP 服务")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_mcp_list)

    sp = sub.add_parser("mcp-add", help="登记远程 HTTP/SSE 或本地 stdio MCP 服务")
    sp.add_argument("name")
    sp.add_argument("--url", help="远程 MCP URL")
    sp.add_argument("--command", help="本地 stdio MCP 启动命令")
    sp.add_argument("--arg", action="append", help="传递给 --command 的参数（可重复）")
    sp.add_argument("--cwd", help="本地 stdio MCP 工作目录")
    sp.add_argument("--env", action="append", help="环境变量 KEY=VALUE（可重复）")
    sp.add_argument("--env-var", action="append", help="记录需从宿主环境透传的环境变量名（可重复）")
    sp.add_argument("--header", action="append", help="远程 HTTP 请求头 Key:Value（可重复）")
    sp.add_argument("--startup-timeout", type=float, help="上游启动/握手超时秒数（默认 30）")
    sp.add_argument("--tool-timeout", type=float, help="上游工具调用超时秒数（默认 60）")
    sp.add_argument("--agents", default="all", help="生效客户端列表，逗号分隔，默认 all")
    sp.add_argument("--disabled", action="store_true", help="登记为禁用状态")
    sp.set_defaults(func=_cmd_mcp_add)

    sp = sub.add_parser("mcp-remove", help="从清单移除 MCP 服务")
    sp.add_argument("name")
    sp.set_defaults(func=_cmd_mcp_remove)

    sp = sub.add_parser("mcp-refresh", help="刷新层级2网关的上游 MCP 工具目录缓存")
    sp.add_argument("name", nargs="?", help="可选：仅刷新指定 MCP 服务")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_mcp_refresh)

    sp = sub.add_parser("sync-mcp", help="将 skillhub.json 中的 MCP 服务同步到各 Agent 客户端")
    sp.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入文件")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_sync_mcp)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
