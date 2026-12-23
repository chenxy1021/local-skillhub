"""Sync routing protocol blocks into agent instruction files, SKILLS.md, and pinned symlinks."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from skillhub.config import atomic_write_text
from skillhub.parser import SkillRecord

BEGIN_MARKER = "<!-- skillhub:begin -->"
END_MARKER = "<!-- skillhub:end -->"
MARKER_BLOCK_RE = re.compile(
    rf"{re.escape(BEGIN_MARKER)}.*?{re.escape(END_MARKER)}",
    re.DOTALL,
)


def render_managed_block(manifest: dict[str, Any], skill_count: int) -> str:
    protocol = str(manifest.get("routing_protocol", "")).strip()
    return (
        f"{BEGIN_MARKER}\n"
        f"{protocol}\n\n"
        f"> 当前由 `local-skillhub` 托管，共索引 **{skill_count}** 个技能（事实源：`~/.agents/skills`）。\n"
        f"{END_MARKER}"
    )


def apply_marker_block(existing_text: str, managed_block: str) -> str:
    """Replace existing managed block (repairing an unclosed BEGIN marker) or append cleanly."""
    if MARKER_BLOCK_RE.search(existing_text):
        return MARKER_BLOCK_RE.sub(lambda _: managed_block, existing_text, count=1)
    orphan_idx = existing_text.find(BEGIN_MARKER)
    if orphan_idx != -1:
        prefix = existing_text[:orphan_idx].rstrip("\n")
        sep = "\n\n" if prefix else ""
        return f"{prefix}{sep}{managed_block}\n"
    sep = "\n\n" if existing_text and not existing_text.endswith("\n\n") else ("\n" if existing_text and not existing_text.endswith("\n") else "")
    return f"{existing_text}{sep}{managed_block}\n"


def render_skills_markdown(records: list[SkillRecord]) -> str:
    """Generate a clean read-only SKILLS.md overview from indexed SkillRecords."""
    by_cat: dict[str, list[SkillRecord]] = {}
    for r in records:
        by_cat.setdefault(r.category or "general", []).append(r)

    lines: list[str] = [
        "# 技能清单（由 local-skillhub 自动生成）",
        "",
        f"> 单一事实源：`~/.agents/skills` | 当前已索引 **{len(records)}** 个技能 | 请勿手工修改本文件，运行 `skillhub sync` 自动刷新。",
        "",
        "| 技能 | 分层 | 状态 | 说明 | 位置 |",
        "|---|---|---|---|---|",
    ]
    for r in sorted(records, key=lambda x: (x.category.lower(), x.name.lower())):
        desc = (r.description or "—").replace("|", "\\|").replace("\n", " ")
        if len(desc) > 100:
            desc = desc[:97] + "..."
        lines.append(f"| `{r.name}` | `{r.tier}` | `{r.status}` | {desc} | `{r.path}` |")
    lines.append("")
    return "\n".join(lines)


def sync_all(
    skills_root: Path,
    manifest: dict[str, Any],
    records: list[SkillRecord],
    dry_run: bool = False,
    write_skills_md: bool = False,
) -> dict[str, Any]:
    """Sync managed routing blocks to configured agent files and optionally pinned symlinks."""
    managed_block = render_managed_block(manifest, len(records))
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "instructions": [],
        "symlinks": [],
        "skills_md": None,
    }

    for agent_cfg in manifest.get("agents", []):
        agent_name = str(agent_cfg.get("name", "unknown"))
        inst_raw = agent_cfg.get("instruction_file")
        if inst_raw:
            inst_path = Path(str(inst_raw)).expanduser()
            try:
                if not inst_path.exists():
                    report["instructions"].append(
                        {"agent": agent_name, "path": str(inst_path), "action": "skipped_missing"}
                    )
                else:
                    old_text = inst_path.read_text(encoding="utf-8")
                    new_text = apply_marker_block(old_text, managed_block)
                    if new_text == old_text:
                        report["instructions"].append(
                            {"agent": agent_name, "path": str(inst_path), "action": "unchanged"}
                        )
                    else:
                        if not dry_run:
                            atomic_write_text(inst_path, new_text)
                        report["instructions"].append(
                            {
                                "agent": agent_name,
                                "path": str(inst_path),
                                "action": "would_update" if dry_run else "updated",
                            }
                        )
            except PermissionError:
                report["instructions"].append(
                    {"agent": agent_name, "path": str(inst_path), "action": "permission_denied"}
                )

        if agent_cfg.get("sync_pinned_symlinks") and agent_cfg.get("skills_dir"):
            target_dir = Path(str(agent_cfg["skills_dir"])).expanduser()
            pinned = [r for r in records if r.tier == "pinned" and r.source_type != "external"]
            for r in pinned:
                link_path = target_dir / r.name
                src_path = Path(r.path)
                try:
                    if link_path.is_symlink() and os.readlink(link_path) == str(src_path):
                        continue
                    if link_path.exists() and not link_path.is_symlink():
                        report["symlinks"].append(
                            {"agent": agent_name, "skill": r.name, "action": "conflict_real_dir"}
                        )
                        continue
                    if not dry_run:
                        target_dir.mkdir(parents=True, exist_ok=True)
                        if link_path.is_symlink():
                            link_path.unlink()
                        os.symlink(src_path, link_path)
                    report["symlinks"].append(
                        {
                            "agent": agent_name,
                            "skill": r.name,
                            "target": str(link_path),
                            "action": "would_link" if dry_run else "linked",
                        }
                    )
                except PermissionError:
                    report["symlinks"].append(
                        {"agent": agent_name, "skill": r.name, "action": "permission_denied"}
                    )

    if write_skills_md:
        skills_md_path = skills_root / "SKILLS.md"
        rendered = render_skills_markdown(records)
        old = skills_md_path.read_text(encoding="utf-8") if skills_md_path.exists() else ""
        if rendered == old:
            report["skills_md"] = "unchanged"
        else:
            if not dry_run:
                atomic_write_text(skills_md_path, rendered)
            report["skills_md"] = "would_update" if dry_run else "updated"

    return report
