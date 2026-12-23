"""Diagnostics (doctor), metadata tagging, and soft enable/disable for local-skillhub."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

from skillhub.config import load_manifest, save_manifest
from skillhub.db import compute_stats, count_cached_mcp_tools, list_indexed_skills, open_db, rebuild_index
from skillhub.parser import scan_all_skills

CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _dedup_tags(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        t = str(raw).strip()
        if not t:
            continue
        key = t.lower()
        if key not in seen:
            seen.add(key)
            out.append(t)
    return out


def _find_manifest_entry(
    skills_root: Path,
    manifest: dict[str, Any],
    name: str,
) -> tuple[dict[str, Any], str]:
    """Locate or materialize a manifest entry for a skill (local or external)."""
    skills_map = manifest.setdefault("skills", {})
    for key, val in skills_map.items():
        if key.lower() == name.lower() and isinstance(val, dict):
            return val, key

    for ext in manifest.get("external_skills", []):
        if isinstance(ext, dict) and str(ext.get("name", "")).lower() == name.lower():
            return ext, str(ext.get("name") or name)

    # Check if skill directory exists on disk even if not yet listed in manifest["skills"]
    for rec in scan_all_skills(skills_root, manifest):
        if rec.name.lower() == name.lower():
            entry = skills_map.setdefault(rec.name, {"name": rec.name, "tier": rec.tier})
            return entry, rec.name

    raise ValueError(f"未找到技能: {name}")


def update_skill_tags(
    skills_root: Path,
    name: str,
    *,
    category: str | None = None,
    tags: list[str] | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    clear_tags: bool = False,
) -> dict[str, Any]:
    """Update category and/or tags for a skill in skillhub.json."""
    manifest = load_manifest(skills_root)
    entry, canonical_name = _find_manifest_entry(skills_root, manifest, name)

    if category is not None:
        cleaned_cat = category.strip()
        if not cleaned_cat:
            raise ValueError("category 不能为空")
        entry["category"] = cleaned_cat

    current = [str(t).strip() for t in (entry.get("tags") or []) if str(t).strip()]
    if clear_tags:
        current = []
    if tags is not None:
        current = _dedup_tags(tags)
    if add_tags:
        current = _dedup_tags(current + list(add_tags))
    if remove_tags:
        drop = {t.strip().lower() for t in remove_tags if t.strip()}
        current = [t for t in current if t.lower() not in drop]

    if clear_tags or tags is not None or add_tags or remove_tags:
        entry["tags"] = current

    save_manifest(skills_root, manifest)
    return {
        "name": canonical_name,
        "category": entry.get("category", "general"),
        "tags": list(entry.get("tags") or []),
    }


def set_skills_enabled(
    skills_root: Path,
    patterns: list[str],
    *,
    enabled: bool,
) -> dict[str, Any]:
    """Enable or disable one or more skills by exact name or glob pattern."""
    if not patterns:
        raise ValueError("请至少提供一个技能名或通配符模式。")

    manifest = load_manifest(skills_root)
    records = scan_all_skills(skills_root, manifest)
    skills_map = manifest.setdefault("skills", {})
    external_list = manifest.setdefault("external_skills", [])

    ext_by_lower: dict[str, dict[str, Any]] = {
        str(e.get("name", "")).lower(): e
        for e in external_list
        if isinstance(e, dict) and e.get("name")
    }

    matched: list[str] = []
    matched_set: set[str] = set()
    unmatched_patterns: list[str] = []

    for pat in patterns:
        pat_l = pat.strip().lower()
        if not pat_l:
            continue
        hit_any = False
        for rec in records:
            name_l = rec.name.lower()
            if name_l == pat_l or fnmatch.fnmatchcase(name_l, pat_l):
                hit_any = True
                if rec.name not in matched_set:
                    matched_set.add(rec.name)
                    matched.append(rec.name)
                    if name_l in ext_by_lower:
                        ext_by_lower[name_l]["enabled"] = bool(enabled)
                    else:
                        # Prefer existing manifest key case if present
                        existing_key = next(
                            (k for k in skills_map if k.lower() == name_l),
                            rec.name,
                        )
                        entry = skills_map.setdefault(
                            existing_key,
                            {"name": existing_key, "tier": rec.tier},
                        )
                        entry["enabled"] = bool(enabled)
        if not hit_any:
            unmatched_patterns.append(pat)

    if matched:
        save_manifest(skills_root, manifest)

    return {
        "enabled": bool(enabled),
        "matched": matched,
        "unmatched_patterns": unmatched_patterns,
    }


def _compute_index_diff(
    records: list[Any],
    indexed: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare scanned disk records against currently indexed SQLite rows."""
    by_disk = {r.name: r for r in records}
    by_db = {i["name"]: i for i in indexed}

    added = sorted(name for name in by_disk if name not in by_db)
    removed = sorted(name for name in by_db if name not in by_disk)
    modified: list[dict[str, Any]] = []
    unchanged = 0

    for name in sorted(set(by_disk.keys()) & set(by_db.keys())):
        rec = by_disk[name]
        row = by_db[name]
        changes: list[str] = []
        if rec.content_hash != row.get("content_hash", ""):
            changes.append("content")
        if bool(rec.enabled) != bool(row.get("enabled", True)):
            changes.append("enabled")
        if rec.status != row.get("status", "ok"):
            changes.append("status")
        if rec.tier != row.get("tier", "routed"):
            changes.append("tier")
        if rec.category != row.get("category", "general"):
            changes.append("category")
        if list(rec.tags) != list(row.get("tags") or []):
            changes.append("tags")
        if rec.description != row.get("description", ""):
            changes.append("description")
        if changes:
            modified.append({"name": name, "fields": changes})
        else:
            unchanged += 1

    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "unchanged_count": unchanged,
        "has_changes": bool(added or removed or modified),
    }


def preview_scan_diff(skills_root: Path) -> dict[str, Any]:
    """Preview what `skillhub scan` would add, remove, or modify without writing to SQLite."""
    manifest = load_manifest(skills_root)
    records = scan_all_skills(skills_root, manifest)
    conn = open_db(skills_root)
    try:
        indexed = list_indexed_skills(conn, include_disabled=True)
    finally:
        conn.close()

    diff = _compute_index_diff(records, indexed)
    status_issues = [
        {"name": r.name, "status": r.status, "path": r.path}
        for r in records
        if r.status != "ok"
    ]
    return {
        "dry_run": True,
        "skills_root": str(skills_root),
        "scanned_count": len(records),
        "indexed_count": len(indexed),
        **diff,
        "status_issues": status_issues,
    }


def run_doctor(
    skills_root: Path,
    *,
    days: int = 30,
    recall_threshold: int = 3,
    check_mcp: bool = False,
    fix: bool = False,
) -> dict[str, Any]:
    """Run health diagnostics across skills, metadata, telemetry, and MCP gateway.

    When `fix=True`, performs safe, non-destructive repairs only (rebuilding stale
    SQLite index and optionally refreshing uncached MCP catalogs when `check_mcp=True`).
    Never deletes user skill directories or edits manual instruction rules.
    """
    manifest = load_manifest(skills_root)
    records = scan_all_skills(skills_root, manifest)
    fix_actions: list[str] = []

    conn = open_db(skills_root)
    try:
        indexed = list_indexed_skills(conn, include_disabled=True)
        index_diff = _compute_index_diff(records, indexed)
        if not indexed and records:
            rebuild_index(conn, records)
            indexed = list_indexed_skills(conn, include_disabled=True)
            index_diff = _compute_index_diff(records, indexed)
            if fix:
                fix_actions.append(f"initialized_index ({len(records)} skills)")
        elif fix and index_diff["has_changes"]:
            rebuild_index(conn, records)
            fix_actions.append(
                "rebuilt_stale_index "
                f"(+{len(index_diff['added'])} / ~{len(index_diff['modified'])} / -{len(index_diff['removed'])})"
            )
            index_diff = _compute_index_diff(records, list_indexed_skills(conn, include_disabled=True))

        stats = compute_stats(conn, days=days, unused_days=days)
        cached_mcp = count_cached_mcp_tools(conn)
    finally:
        conn.close()

    status_issues: list[dict[str, Any]] = []
    disabled_skills: list[str] = []
    missing_tags: list[str] = []
    missing_cjk_tags: list[str] = []
    missing_category: list[str] = []

    manifest_skills = manifest.get("skills", {})
    for rec in records:
        if rec.status != "ok":
            status_issues.append(
                {
                    "name": rec.name,
                    "status": rec.status,
                    "source_type": rec.source_type,
                    "path": rec.path,
                }
            )
        if not rec.enabled:
            disabled_skills.append(rec.name)
            continue

        if not rec.tags:
            missing_tags.append(rec.name)
        elif not any(CJK_CHAR_RE.search(t) for t in rec.tags):
            missing_cjk_tags.append(rec.name)

        m_entry = manifest_skills.get(rec.name)
        if isinstance(m_entry, dict) and not m_entry.get("category"):
            missing_category.append(rec.name)
        elif m_entry is None and rec.category == "general":
            missing_category.append(rec.name)

    disabled_set = set(disabled_skills)
    noisy_skills = [
        item
        for item in stats.get("recalled_never_loaded", [])
        if item["recalled"] >= recall_threshold and item["name"] not in disabled_set
    ]
    unused_enabled = [
        name for name in stats.get("unused_skills", []) if name not in disabled_set
    ]

    mcp_servers_cfg = manifest.get("mcp_servers", {})
    mcp_errors: dict[str, str] = {}
    if check_mcp and mcp_servers_cfg:
        from skillhub.mcp_server import SkillHubMCPServer

        srv = SkillHubMCPServer(skills_root=skills_root)
        try:
            allowed = srv._get_allowed_mcp_servers("all")
            if allowed:
                mcp_errors = srv.refresh_mcp_catalog(allowed, force=True)
                cached_mcp = count_cached_mcp_tools(srv.conn)
                if fix:
                    fix_actions.append(f"refreshed_mcp_catalog ({len(allowed)} servers)")
        finally:
            srv.close()

    mcp_summary: list[dict[str, Any]] = []
    for name, cfg in sorted(mcp_servers_cfg.items()):
        enabled_flag = bool(cfg.get("enabled", True))
        tools_cnt = cached_mcp.get(name, 0)
        item: dict[str, Any] = {
            "name": name,
            "transport": cfg.get("transport", "stdio"),
            "enabled": enabled_flag,
            "cached_tools": tools_cnt,
            "needs_refresh": enabled_flag and tools_cnt == 0,
        }
        if name in mcp_errors:
            item["error"] = mcp_errors[name]
        mcp_summary.append(item)

    manual_actions: list[str] = []
    for issue in status_issues:
        if issue["status"] == "broken_symlink":
            manual_actions.append(f"rm {issue['path']}  # 移除失效软链 {issue['name']}")
        elif issue["status"] == "missing":
            manual_actions.append(f"skillhub remove {issue['name']}  # 清理缺失的外部技能登记")

    return {
        "skills_root": str(skills_root),
        "total_skills": len(records),
        "enabled_skills": len(records) - len(disabled_skills),
        "disabled_skills": disabled_skills,
        "index_stale": index_diff["has_changes"],
        "index_diff": index_diff,
        "status_issues": status_issues,
        "missing_tags": missing_tags,
        "missing_cjk_tags": missing_cjk_tags,
        "missing_category": missing_category,
        "noisy_skills": noisy_skills,
        "unused_enabled_count": len(unused_enabled),
        "window_days": days,
        "recall_threshold": recall_threshold,
        "mcp_checked_live": check_mcp,
        "mcp_servers": mcp_summary,
        "fix_applied": fix,
        "fix_actions": fix_actions,
        "manual_actions_required": manual_actions,
    }
