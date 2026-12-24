"""SKILL.md frontmatter parser and directory scanner for local-skillhub."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from skillhub.context import infer_skill_scopes

FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
KV_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")


@dataclass
class SkillRecord:
    name: str
    description: str
    path: str
    skill_md_path: str
    version: str = ""
    tier: str = "routed"
    category: str = "general"
    tags: list[str] = field(default_factory=list)
    agents: list[str] = field(default_factory=lambda: ["all"])
    source_type: str = "local"
    source_url: str = ""
    commit: str = ""
    content_hash: str = ""
    body_preview: str = ""
    is_symlink: bool = False
    symlink_target: str = ""
    status: str = "ok"
    enabled: bool = True
    scopes: list[str] = field(default_factory=list)


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        inner = val[1:-1]
        if val[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n")
        return inner.strip()
    return val


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse simple YAML frontmatter without external dependencies."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    raw_yaml = match.group(1)
    body = text[match.end():]
    meta: dict[str, Any] = {}
    lines = raw_yaml.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m = KV_LINE_RE.match(line)
        if not m:
            i += 1
            continue
        key, raw_val = m.group(1).strip().lower(), m.group(2).strip()
        if raw_val in ("|", ">", "|-", ">-"):
            block_lines: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()):
                block_lines.append(lines[i].strip())
                i += 1
            joiner = "\n" if raw_val.startswith("|") else " "
            meta[key] = joiner.join(b for b in block_lines if b).strip()
            continue
        if raw_val == "":
            # Possibly a YAML list on following lines
            items: list[str] = []
            j = i + 1
            while j < len(lines) and re.match(r"^\s*-\s+", lines[j]):
                items.append(_strip_quotes(re.sub(r"^\s*-\s+", "", lines[j])))
                j += 1
            if items:
                meta[key] = items
                i = j
                continue
            meta[key] = ""
            i += 1
            continue
        if raw_val.startswith("[") and raw_val.endswith("]"):
            inner = raw_val[1:-1].strip()
            meta[key] = [_strip_quotes(x) for x in inner.split(",") if x.strip()] if inner else []
        else:
            meta[key] = _strip_quotes(raw_val)
        i += 1

    return meta, body


def _as_list(val: Any, default: list[str]) -> list[str]:
    if isinstance(val, list):
        cleaned = [str(v).strip() for v in val if str(v).strip()]
        return cleaned or list(default)
    if isinstance(val, str) and val.strip():
        return [x.strip() for x in val.split(",") if x.strip()]
    return list(default)


def compute_skill_hash(skill_dir: Path) -> str:
    """Compute deterministic sha256 over key skill files (SKILL.md + top-level scripts/configs)."""
    hasher = hashlib.sha256()
    skill_md = skill_dir / "SKILL.md"
    if skill_md.is_file():
        hasher.update(b"SKILL.md\0")
        hasher.update(skill_md.read_bytes())
    return hasher.hexdigest()[:16]


def load_skill_from_dir(
    skill_dir: Path,
    manifest_entry: dict[str, Any] | None = None,
    source_type_default: str = "local",
) -> SkillRecord | None:
    """Read a single skill directory (or symlink) safely, tolerating unreadable external links."""
    manifest_entry = manifest_entry or {}
    name_fallback = manifest_entry.get("name") or skill_dir.name
    is_link = skill_dir.is_symlink()
    link_target = ""
    if is_link:
        try:
            link_target = os.readlink(skill_dir)
        except OSError:
            link_target = ""

    try:
        if is_link and not skill_dir.exists():
            return SkillRecord(
                name=name_fallback,
                description=manifest_entry.get("description", ""),
                path=str(skill_dir),
                skill_md_path=str(skill_dir / "SKILL.md"),
                version=str(manifest_entry.get("version", "")),
                tier=str(manifest_entry.get("tier", "routed")),
                category=str(manifest_entry.get("category", "general")),
                tags=_as_list(manifest_entry.get("tags"), []),
                agents=_as_list(manifest_entry.get("agents"), ["all"]),
                source_type=str(manifest_entry.get("source_type", "symlink")),
                source_url=str(manifest_entry.get("source_url", link_target)),
                commit=str(manifest_entry.get("commit", "")),
                content_hash="",
                body_preview="",
                is_symlink=True,
                symlink_target=link_target,
                status="broken_symlink",
                enabled=bool(manifest_entry.get("enabled", True)),
            )
        if not skill_dir.is_dir():
            return None
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            return None
        raw = skill_md.read_text(encoding="utf-8", errors="replace")
        meta, body = parse_frontmatter(raw)
        content_hash = compute_skill_hash(skill_dir)
        status = "ok"
    except PermissionError:
        return SkillRecord(
            name=name_fallback,
            description=manifest_entry.get("description", ""),
            path=str(skill_dir),
            skill_md_path=str(skill_dir / "SKILL.md"),
            version=str(manifest_entry.get("version", "")),
            tier=str(manifest_entry.get("tier", "routed")),
            category=str(manifest_entry.get("category", "general")),
            tags=_as_list(manifest_entry.get("tags"), []),
            agents=_as_list(manifest_entry.get("agents"), ["all"]),
            source_type=str(manifest_entry.get("source_type", "symlink" if is_link else source_type_default)),
            source_url=str(manifest_entry.get("source_url", link_target)),
            commit=str(manifest_entry.get("commit", "")),
            content_hash="",
            body_preview="",
            is_symlink=is_link,
            symlink_target=link_target,
            status="unreadable_symlink" if is_link else "permission_denied",
            enabled=bool(manifest_entry.get("enabled", True)),
        )
    except OSError:
        return SkillRecord(
            name=name_fallback,
            description=manifest_entry.get("description", ""),
            path=str(skill_dir),
            skill_md_path=str(skill_dir / "SKILL.md"),
            version=str(manifest_entry.get("version", "")),
            tier=str(manifest_entry.get("tier", "routed")),
            category=str(manifest_entry.get("category", "general")),
            tags=_as_list(manifest_entry.get("tags"), []),
            agents=_as_list(manifest_entry.get("agents"), ["all"]),
            source_type=str(manifest_entry.get("source_type", "symlink" if is_link else source_type_default)),
            source_url=str(manifest_entry.get("source_url", link_target)),
            commit=str(manifest_entry.get("commit", "")),
            content_hash="",
            body_preview="",
            is_symlink=is_link,
            symlink_target=link_target,
            status="broken_symlink" if is_link else "error",
            enabled=bool(manifest_entry.get("enabled", True)),
        )

    skill_name = str(meta.get("name") or name_fallback).strip()
    description = str(meta.get("description") or manifest_entry.get("description") or "").strip()
    if not description:
        # Fallback to first non-heading line of body
        for line in body.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                description = s[:200]
                break

    body_preview = " ".join(body.split())[:600]
    tags = _as_list(manifest_entry.get("tags") or meta.get("tags"), [])
    agents = _as_list(manifest_entry.get("agents") or meta.get("agents"), ["all"])
    tier = str(manifest_entry.get("tier") or meta.get("tier") or "routed").strip()
    category = str(manifest_entry.get("category") or meta.get("category") or "general").strip()
    version = str(meta.get("version") or manifest_entry.get("version") or "").strip()
    source_type = str(
        manifest_entry.get("source_type")
        or ("symlink" if is_link else source_type_default)
    )
    source_url = str(manifest_entry.get("source_url") or link_target or "")
    commit = str(manifest_entry.get("commit") or "")

    explicit_scopes = manifest_entry.get("scopes")
    scopes = infer_skill_scopes(
        name=skill_name,
        category=category,
        tags=tags,
        description=description,
        explicit_scopes=explicit_scopes if isinstance(explicit_scopes, list) else None,
    )
    return SkillRecord(
        name=skill_name,
        description=description,
        path=str(skill_dir),
        skill_md_path=str(skill_md),
        version=version,
        tier=tier,
        category=category,
        tags=tags,
        agents=agents,
        source_type=source_type,
        source_url=source_url,
        commit=commit,
        content_hash=content_hash,
        body_preview=body_preview,
        is_symlink=is_link,
        symlink_target=link_target,
        status=status,
        enabled=bool(manifest_entry.get("enabled", True)),
        scopes=scopes,
    )


def scan_all_skills(skills_root: Path, manifest: dict[str, Any]) -> list[SkillRecord]:
    """Scan SSOT root directory plus registered external_skills in manifest."""
    records: list[SkillRecord] = []
    seen_names: set[str] = set()
    manifest_skills: dict[str, Any] = manifest.get("skills", {})

    if skills_root.exists():
        for entry in sorted(skills_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith("."):
                continue
            if not entry.is_symlink() and not entry.is_dir():
                continue
            m_entry = manifest_skills.get(entry.name, {})
            rec = load_skill_from_dir(entry, manifest_entry=m_entry, source_type_default="local")
            if rec is not None:
                records.append(rec)
                seen_names.add(rec.name)

    for ext in manifest.get("external_skills", []):
        if not isinstance(ext, dict) or not ext.get("path"):
            continue
        ext_path = Path(str(ext["path"])).expanduser()
        rec = load_skill_from_dir(ext_path, manifest_entry=ext, source_type_default="external")
        if rec is None:
            # Register metadata-only entry if path doesn't exist yet on this machine
            name = str(ext.get("name") or ext_path.name)
            rec = SkillRecord(
                name=name,
                description=str(ext.get("description", "")),
                path=str(ext_path),
                skill_md_path=str(ext_path / "SKILL.md"),
                version=str(ext.get("version", "")),
                tier=str(ext.get("tier", "routed")),
                category=str(ext.get("category", "external")),
                tags=_as_list(ext.get("tags"), []),
                agents=_as_list(ext.get("agents"), ["all"]),
                source_type="external",
                source_url=str(ext.get("path", "")),
                status="missing",
                enabled=bool(ext.get("enabled", True)),
            )
        if rec.name not in seen_names:
            records.append(rec)
            seen_names.add(rec.name)

    return sorted(records, key=lambda r: r.name.lower())
