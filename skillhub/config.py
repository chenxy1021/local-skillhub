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

DEFAULT_ROUTING_PROTOCOL = """## Skill & MCP Routing (local-skillhub)

- 唯一事实源：`~/.agents/skills`（`skillhub` 同时作为技能路由器与 MCP 聚合网关）。
- **调用技能**：涉及外部工具、本地 CLI、私有平台接口或专项工作流时，先调用 `search_skills(query, agent, cwd)` 检索（传入当前项目工作目录 `cwd`，自动匹配当前项目适用场景并过滤无关平台技能）；命中后再调用 `load_skill(name)` 读取完整 `SKILL.md` 执行。通用编程、分析与写作优先直接完成，不必硬套技能。
- **视频制作路由（按输入与交付物选技能，不要只搜「做视频」）**：
  - **HTML / 网页 / 代码渲染视频**：先 `load_skill("hyperframes")`，再按需加载 `hyperframes-cli`、`hyperframes-registry`、`media-use`；网页式动画、动效图形或 OpenFilm 项目用 `openfilm`；迁移 Remotion / Motion Canvas / Three.js / Canvas 项目用 `remotion-to-hyperframes`。
  - **Remotion / 产品宣传片**：先 `load_skill("remotion-best-practices")` 选择对应模块；从前端项目或网页制作电影感产品视频用 `video-shotcraft`；GFlow 完整视频用 `video-production`，单个 Veo 片段用 `gflow-cli`。
  - **口播 / 解说 / 文案转视频**：先 `load_skill("video-talkcraft")`；需要完整旁白或口播音频项目时用 `breeze-audio-studio`。
  - **已有视频配音 / 旁白**：先 `load_skill("breeze-audio-studio")`（短片段可用 `breeze-audio`）；完整语音驱动视频用 `breeze-video-lab`，从网站生成旁白视频用 `website-to-breeze-video`。只有 Breeze 不可用、用户明确指定其他工具，或必须在生成画面内同步口型时才换方案。
  - **已有素材剪辑 / 字幕 / 转码 / 质检**：剪辑、字幕、转码用 `ffmpeg-skill`，镜头与成片质检用 `review-video-scenes`。
  - **参考视频拆解 / 复刻**：分析成片方法与镜头用 `rea-video`；重建为可编辑 HyperFrames 项目用 `reverse-any-video`。
  - 检索词带上来源和交付物（如「网页做产品宣传片」「中文口播视频」「剪视频加字幕」「拆解参考视频」）；用户点名技能时直接加载该技能。
- **调用上游 MCP 工具（网关按需代理）**：需要外部 MCP 能力（如文档检索、平台工具）时，先调用 `search_mcp_tools(query, agent)` 发现工具与参数 schema，再调用 `call_mcp_tool(server, tool, arguments, agent)` 执行；不确定装了哪些上游 MCP 可先调 `list_mcp_servers`。
- **四大自运行门禁（按返工成本自动拦截，命中直接 `load_skill`）**：
  - **想法 / 新坑**：新建项目、跨模块功能或粗糙想法且存在会改变方向的模糊点时，先 `load_skill("interview-me")`（需求对齐，一次一题、最多 3～5 题并附推荐默认项）或 `load_skill("idea-refine")`（想法发散与压测），确认后再动手。
  - **界面 / 视觉设计**：新建页面或大改 UI 时，动手前先 `load_skill("design-system")` 或 `load_skill("design-first-ui-prompting")` 定方向；完成后过一遍 `load_skill("audit-ai-design-slop")` 或 `load_skill("impeccable")` 自检。
  - **对外写作 / 文案**：对外长文、官网/产品文案、发布公告或重要邮件完稿前，过一遍 `load_skill("anti-ai-writing")` 去除 AI 腔并核对事实。
  - **代码排错 / 安全 / 交付**：复杂排错先 `load_skill("systematic-debugging")`；涉鉴权/密钥/用户输入/外部接口先 `load_skill("security-and-hardening")`；高风险架构改动可用 `doubt-driven-development` 复核；宣称完成前必须 `load_skill("verification-before-completion")` 并附真实测试或运行证据。
  - **免拦截边界与口令覆盖**：单文件小改、修明确报错、已有现成规范或仅缺次要细节时直接按最佳默认完成并说明假设，不要反问；用户说「直接做/先出一版/按默认来」则跳过提问门禁，说「先讨论/先问我」则强制先问。
- **新增 / 维护技能、CLI 与 MCP（禁止散装到各 Agent 私有目录）**：
  - Git 技能：`skillhub install <git-url> [--subdir <path>] [--name <name>]`
  - 本地自写技能：放入 `~/.agents/skills/<name>/SKILL.md`，然后运行 `skillhub scan`
  - 纯 CLI 工具：全局安装 CLI（`brew` / `uv tool` / `npm -g`）后，在 `~/.agents/skills/<name>/SKILL.md` 写一份薄包装技能（触发场景、常用命令与注意事项），再运行 `skillhub scan`
  - 项目级/外部技能：登记到 `~/.agents/skills/skillhub.json` 的 `external_skills`，然后运行 `skillhub scan`
  - 新增 MCP 服务（无需改 6 个 Agent 配置）：`skillhub mcp-add <name> (--url <url> | --command <cmd>)` 后运行 `skillhub mcp-refresh <name>`，即可直接通过 `skillhub` 网关按需调用
  - 每次安装或新增技能、CLI 包装技能、外部技能后，必须补齐 `category` 与中文触发 `tags`（覆盖使用场景、输入物和交付物），重建索引并用中文意图验证检索命中；不得留成无标签的 `general` 条目
  - 卸载、查更新、升级用 `remove` / `check` / `update`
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
