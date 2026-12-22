"""Configuration, paths, and manifest/lockfile management for local-skillhub."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_SKILLS_ROOT = Path.home() / ".agents" / "skills"
MANIFEST_FILENAME = "skillhub.json"
STATE_DIRNAME = ".skillhub"
DB_FILENAME = "skillhub.db"

DEFAULT_AGENT_TARGETS: list[dict[str, Any]] = [
    {
        "name": "claude",
        "instruction_file": "~/.claude/CLAUDE.md",
        "skills_dir": "~/.claude/skills",
        "sync_pinned_symlinks": False,
    },
    {
        "name": "codex",
        "instruction_file": "~/.codex/AGENTS.md",
        "skills_dir": "~/.codex/skills",
        "sync_pinned_symlinks": False,
    },
    {
        "name": "pi",
        "instruction_file": "~/.pi/agent/AGENTS.md",
        "skills_dir": "~/.pi/agent/skills",
        "sync_pinned_symlinks": False,
    },
    {
        "name": "opencode",
        "instruction_file": "~/.config/opencode/AGENTS.md",
        "skills_dir": "~/.config/opencode/skills",
        "sync_pinned_symlinks": False,
    },
    {
        "name": "gemini",
        "instruction_file": "~/.gemini/GEMINI.md",
        "skills_dir": "~/.gemini/config/skills",
        "sync_pinned_symlinks": False,
    },
    {
        "name": "gemini-routing",
        "instruction_file": "~/.gemini/config/rules/skill-routing.md",
        "skills_dir": None,
        "sync_pinned_symlinks": False,
    },
]

DEFAULT_ROUTING_PROTOCOL = """## Skill Routing & Management (local-skillhub)

- 唯一事实源：`~/.agents/skills`（通过 `skillhub-mcp` 统一检索与按需加载）。
- **调用技能**：涉及外部工具、本地 CLI、私有平台接口或专项工作流时，先调用 `search_skills(query, agent)` 检索；命中后再调用 `load_skill(name)` 读取完整 `SKILL.md` 执行。通用编程、分析与写作优先直接完成，不必硬套技能。
- **新增 / 删除 / 更新技能（禁止散装到各 Agent 私有目录）**：
  - Git 技能：`python3 -m skillhub install <git-url> [--subdir <path>] [--name <name>]`
  - 本地自写技能：放入 `~/.agents/skills/<name>/SKILL.md`，然后运行 `python3 -m skillhub scan`
  - 项目级/外部技能：登记到 `~/.agents/skills/skillhub.json` 的 `external_skills`，然后运行 `python3 -m skillhub scan`
  - 英文描述技能：顺手在 `SKILL.md` frontmatter 或 `skillhub.json` 补中文 `tags` 以保证中文检索命中
  - 卸载/查更新/升级：`remove <name>` / `check` / `update`；如需刷新各 Agent 指令计数，再运行 `sync`
- **新增 / 同步 MCP 服务**：统一用 `python3 -m skillhub mcp-add <name> (--url <url> | --command <cmd>)` 登记到 `skillhub.json`，再运行 `python3 -m skillhub sync-mcp --dry-run` 预览后 `sync-mcp` 分发到各 Agent。
"""


def resolve_skills_root(override: str | Path | None = None) -> Path:
    """Resolve the SSOT skills root directory."""
    if override:
        return Path(override).expanduser().resolve()
    env_root = os.environ.get("SKILLHUB_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return DEFAULT_SKILLS_ROOT.expanduser().resolve()


def get_manifest_path(skills_root: Path) -> Path:
    return skills_root / MANIFEST_FILENAME


def get_state_dir(skills_root: Path) -> Path:
    return skills_root / STATE_DIRNAME


def get_db_path(skills_root: Path) -> Path:
    return get_state_dir(skills_root) / DB_FILENAME


def default_manifest(skills_root: Path | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "skills_root": str(skills_root or DEFAULT_SKILLS_ROOT),
        "routing_protocol": DEFAULT_ROUTING_PROTOCOL.strip(),
        "agents": [dict(a) for a in DEFAULT_AGENT_TARGETS],
        "skills": {},
        "external_skills": [],
        "mcp_servers": {},
    }


def atomic_write_text(target: Path, content: str) -> None:
    """Write text atomically to avoid partial/corrupted files on crash."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_manifest(skills_root: Path) -> dict[str, Any]:
    """Load skillhub.json or return default structure if absent."""
    path = get_manifest_path(skills_root)
    if not path.exists():
        return default_manifest(skills_root)
    data = json.loads(path.read_text(encoding="utf-8"))
    base = default_manifest(skills_root)
    base.update(data)
    if not isinstance(base.get("skills"), dict):
        base["skills"] = {}
    if not isinstance(base.get("external_skills"), list):
        base["external_skills"] = []
    if not isinstance(base.get("agents"), list):
        base["agents"] = [dict(a) for a in DEFAULT_AGENT_TARGETS]
    if not isinstance(base.get("mcp_servers"), dict):
        base["mcp_servers"] = {}
    return base


def save_manifest(skills_root: Path, manifest: dict[str, Any]) -> Path:
    """Atomically persist skillhub.json."""
    path = get_manifest_path(skills_root)
    content = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, content)
    return path
