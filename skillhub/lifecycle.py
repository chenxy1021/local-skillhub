"""Skill lifecycle management: install, remove, check updates, update, rollback."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from skillhub.config import load_manifest, save_manifest
from skillhub.parser import compute_skill_hash

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def _validate_skill_name(name: str) -> str:
    if not SAFE_NAME_RE.match(name):
        raise ValueError(f"非法技能名: {name!r}（仅允许字母、数字、点、下划线、短横线）")
    return name


def _validate_git_arg(val: str, label: str) -> str:
    if not val or val.startswith("-"):
        raise ValueError(f"非法 {label}: {val!r}")
    return val


def _run_git(args: list[str], cwd: Path | None = None, timeout: int = 60) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def _is_git_url(source: str) -> bool:
    return source.startswith(("https://", "http://", "git@", "ssh://", "file://")) or source.endswith(".git")


def _derive_name_from_source(source: str, subdir: str | None = None) -> str:
    if subdir:
        return Path(subdir.rstrip("/")).name
    base = source.rstrip("/").split("/")[-1]
    if base.endswith(".git"):
        base = base[:-4]
    return base


def _ensure_within_root(skills_root: Path, target: Path) -> None:
    root_resolved = skills_root.resolve()
    # Check parent + name without following final symlink so symlinks inside root are safe
    target_parent = target.parent.resolve()
    if target_parent != root_resolved:
        raise ValueError(f"目标路径越界，拒绝操作: {target}")


def install_skill(
    skills_root: Path,
    source: str,
    name: str | None = None,
    subdir: str | None = None,
    ref: str | None = None,
    tier: str = "routed",
    force: bool = False,
) -> dict[str, Any]:
    """Install a skill from a Git repository or local directory into skills_root."""
    skill_name = _validate_skill_name(name or _derive_name_from_source(source, subdir))
    dest = skills_root / skill_name
    _ensure_within_root(skills_root, dest)

    if dest.exists() or dest.is_symlink():
        if not force:
            raise FileExistsError(f"技能目录已存在: {dest}（加 --force 可覆盖）")
        if dest.is_symlink():
            dest.unlink()
        else:
            shutil.rmtree(dest)

    commit_sha = ""
    source_type = "local"

    if _is_git_url(source):
        _validate_git_arg(source, "git url")
        if ref:
            _validate_git_arg(ref, "git ref")
        source_type = "git"
        with tempfile.TemporaryDirectory(prefix="skillhub-install-") as tmp:
            clone_dir = Path(tmp) / "repo"
            clone_cmd = ["clone", "--depth", "1"]
            if ref:
                clone_cmd.extend(["--branch", ref])
            clone_cmd.extend(["--", source, str(clone_dir)])
            _run_git(clone_cmd)
            commit_sha = _run_git(["rev-parse", "HEAD"], cwd=clone_dir)
            src_dir = (clone_dir / subdir).resolve() if subdir else clone_dir.resolve()
            if not src_dir.is_relative_to(clone_dir.resolve()):
                raise ValueError(f"非法 subdir 路径: {subdir}")
            if not (src_dir / "SKILL.md").is_file():
                raise FileNotFoundError(f"源目录中未找到 SKILL.md: {src_dir}")
            shutil.copytree(src_dir, dest, ignore=shutil.ignore_patterns(".git"))
    else:
        src_path = Path(source).expanduser().resolve()
        if not src_path.is_dir() or not (src_path / "SKILL.md").is_file():
            raise FileNotFoundError(f"本地源目录不存在或缺少 SKILL.md: {src_path}")
        shutil.copytree(src_path, dest, ignore=shutil.ignore_patterns(".git"))

    manifest = load_manifest(skills_root)
    existing = dict(manifest["skills"].get(skill_name, {}))
    existing.update({
        "name": skill_name,
        "tier": tier,
        "source_type": source_type,
        "source_url": source,
        "subdir": subdir or "",
        "ref": ref or "",
        "commit": commit_sha,
        "previous_commit": existing.get("previous_commit", ""),
        "content_hash": compute_skill_hash(dest),
        "installed_at": int(time.time()),
    })
    manifest["skills"][skill_name] = existing
    save_manifest(skills_root, manifest)
    return manifest["skills"][skill_name]


def remove_skill(skills_root: Path, name: str) -> dict[str, Any]:
    """Remove a skill from skills_root (or unregister from external_skills)."""
    _validate_skill_name(name)
    manifest = load_manifest(skills_root)
    target = skills_root / name
    _ensure_within_root(skills_root, target)

    removed_fs = False
    if target.is_symlink():
        target.unlink()
        removed_fs = True
    elif target.is_dir():
        shutil.rmtree(target)
        removed_fs = True

    removed_manifest = manifest["skills"].pop(name, None) is not None
    before_ext = len(manifest["external_skills"])
    manifest["external_skills"] = [
        e for e in manifest["external_skills"] if str(e.get("name", "")) != name
    ]
    removed_ext = len(manifest["external_skills"]) != before_ext

    if not (removed_fs or removed_manifest or removed_ext):
        raise FileNotFoundError(f"未找到技能: {name}")

    save_manifest(skills_root, manifest)
    return {
        "name": name,
        "removed_fs": removed_fs,
        "removed_manifest": removed_manifest,
        "removed_external": removed_ext,
    }


def check_updates(skills_root: Path, name: str | None = None) -> list[dict[str, Any]]:
    """Check upstream Git repositories for newer commits without modifying local files."""
    manifest = load_manifest(skills_root)
    results: list[dict[str, Any]] = []
    for s_name, entry in sorted(manifest.get("skills", {}).items()):
        if name and s_name != name:
            continue
        if entry.get("source_type") != "git" or not entry.get("source_url"):
            continue
        url = str(entry["source_url"])
        ref = str(entry.get("ref") or "HEAD")
        local_commit = str(entry.get("commit") or "")
        try:
            _validate_git_arg(url, "git url")
            _validate_git_arg(ref, "git ref")
            out = _run_git(["ls-remote", "--", url, ref], timeout=20)
            remote_commit = out.split()[0] if out else ""
            status = "up_to_date" if remote_commit and remote_commit == local_commit else "update_available"
            results.append(
                {
                    "name": s_name,
                    "local_commit": local_commit[:10],
                    "remote_commit": remote_commit[:10],
                    "status": status,
                }
            )
        except Exception as exc:
            results.append({"name": s_name, "status": "error", "error": str(exc)})
    return results


def update_skills(skills_root: Path, name: str | None = None) -> list[dict[str, Any]]:
    """Update git-sourced skills and store previous_commit for rollback."""
    manifest = load_manifest(skills_root)
    updated: list[dict[str, Any]] = []
    for s_name, entry in sorted(manifest.get("skills", {}).items()):
        if name and s_name != name:
            continue
        if entry.get("source_type") != "git" or not entry.get("source_url"):
            continue
        old_commit = str(entry.get("commit") or "")
        url = str(entry["source_url"])
        ref = str(entry.get("ref") or "")
        subdir = str(entry.get("subdir") or "") or None
        tier = str(entry.get("tier") or "routed")
        new_entry = install_skill(
            skills_root=skills_root,
            source=url,
            name=s_name,
            subdir=subdir,
            ref=ref or None,
            tier=tier,
            force=True,
        )
        # Preserve previous_commit if commit changed
        m2 = load_manifest(skills_root)
        if old_commit and old_commit != new_entry.get("commit"):
            m2["skills"][s_name]["previous_commit"] = old_commit
            save_manifest(skills_root, m2)
        updated.append(
            {
                "name": s_name,
                "old_commit": old_commit[:10],
                "new_commit": str(new_entry.get("commit", ""))[:10],
                "changed": old_commit != new_entry.get("commit"),
            }
        )
    return updated


def rollback_skill(skills_root: Path, name: str) -> dict[str, Any]:
    """Rollback a git-sourced skill to its previous_commit."""
    _validate_skill_name(name)
    manifest = load_manifest(skills_root)
    entry = manifest.get("skills", {}).get(name)
    if not entry or entry.get("source_type") != "git":
        raise ValueError(f"技能 {name} 不是 Git 托管技能，无法回滚")
    prev = str(entry.get("previous_commit") or "")
    if not prev:
        raise ValueError(f"技能 {name} 没有可回滚的 previous_commit 记录")

    url = str(entry["source_url"])
    subdir = str(entry.get("subdir") or "")
    dest = skills_root / name
    _ensure_within_root(skills_root, dest)

    with tempfile.TemporaryDirectory(prefix="skillhub-rollback-") as tmp:
        clone_dir = Path(tmp) / "repo"
        _run_git(["clone", "--", url, str(clone_dir)])
        _run_git(["checkout", prev], cwd=clone_dir)
        src_dir = (clone_dir / subdir).resolve() if subdir else clone_dir.resolve()
        if not src_dir.is_relative_to(clone_dir.resolve()):
            raise ValueError(f"非法 subdir 路径: {subdir}")
        if not (src_dir / "SKILL.md").is_file():
            raise FileNotFoundError(f"历史提交 {prev} 中未找到 SKILL.md")
        if dest.is_symlink():
            dest.unlink()
        elif dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src_dir, dest, ignore=shutil.ignore_patterns(".git"))

    entry["commit"], entry["previous_commit"] = prev, str(entry.get("commit") or "")
    entry["content_hash"] = compute_skill_hash(dest)
    save_manifest(skills_root, manifest)
    return {"name": name, "rolled_back_to": prev[:10]}
