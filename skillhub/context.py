"""Project context detection, skill applicability scoping, and bilingual intent bridge."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Platform/domain scopes that restrict when a skill applies unless matched by
# the current project context (cwd) or explicitly referenced in the user's query.
_NAME_PREFIX_SCOPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("taptap-", ("taptap",)),
    ("toutiao-", ("toutiao",)),
    ("douyin-", ("douyin",)),
    ("weixin-", ("wechat",)),
    ("wechat-", ("wechat",)),
    ("remotion-", ("remotion", "video")),
    ("godot-", ("godot",)),
    ("unity-", ("unity",)),
    ("bevy-", ("bevy",)),
    ("love2d-", ("love2d", "lua")),
    ("defold-", ("defold", "lua")),
    ("ebitengine-", ("go",)),
    ("blender-", ("3d",)),
    ("unreal-", ("unreal",)),
    ("vercel-", ("web-frontend",)),
    ("react-", ("web-frontend",)),
    ("nextjs-", ("web-frontend",)),
    ("tailwind-", ("web-frontend",)),
    ("hyperframes", ("video", "web-frontend")),
    ("openfilm", ("video",)),
    ("cinetic-", ("video",)),
    ("rea-video", ("video",)),
    ("breeze-video", ("video",)),
    ("breeze-audio", ("audio", "video")),
    ("video-", ("video",)),
)

_CATEGORY_SCOPES: dict[str, tuple[str, ...]] = {
    "taptap-game": ("taptap",),
    "game-development": ("game",),
    "game-combat": ("game",),
    "video": ("video",),
    "video-editing": ("video",),
    "procedural-film": ("video",),
    "3d": ("3d",),
    "illustration": ("design", "illustration"),
    "web-design": ("web-frontend",),
    "design-frontend": ("web-frontend",),
    "ui": ("web-frontend",),
    "mac-development": ("macos",),
    "writing": ("writing",),
    "writing-gate": ("writing",),
}

# Explicit query keywords that activate a scope even outside a matching project.
_QUERY_SCOPE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("taptap", ("taptap", "提审", "带包", "cbt", "obt")),
    ("toutiao", ("头条", "toutiao", "微头条")),
    ("douyin", ("抖音", "douyin")),
    ("wechat", ("微信", "wechat", "weixin", "小程序", "小游戏", "公众号")),
    ("remotion", ("remotion",)),
    ("godot", ("godot",)),
    ("unity", ("unity",)),
    ("bevy", ("bevy",)),
    ("love2d", ("love2d",)),
    ("defold", ("defold",)),
    ("lua", ("lua",)),
    ("electron", ("electron",)),
    ("python", ("python", "pytest", "pyproject", "pip", "uv")),
    ("rust", ("rust", "cargo")),
    ("go", ("golang",)),
    ("video", ("视频", "剪辑", "字幕", "转码", "宣传片", "短片", "片头", "ffmpeg", "video", "film", "animation", "动效")),
    ("audio", ("音频", "配音", "响度", "audio", "tts", "voice")),
    ("3d", ("3d", "blender", "shader", "threejs", "three.js", "模型", "渲染", "材质", "打光")),
    ("game", ("游戏", "关卡", "敌人", "boss", "战斗", "玩法", "背包", "技能树", "npc", "game", "combat", "enemy", "playtest")),
    ("web-frontend", ("界面", "布局", "前端", "网页", "网站", "页面", "样式", "组件", "海报", "落地页", "ui", "ux", "css", "html", "frontend", "react", "tailwind", "design", "polish", "layout")),
    ("writing", ("文章", "写作", "文案", "公文", "润色", "去ai味", "新闻稿", "公众号", "小红书", "writing", "article", "copywriting")),
    ("macos", ("macos", "xcode", "swift", "dmg")),
)

# Concise CN -> EN engineering/creative intent bridge so Chinese queries recall
# English-only SKILL.md entries via FTS5 without arbitrary weight tuning.
_BILINGUAL_INTENT_BRIDGE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("单元测试", ("unit", "test", "tdd")),
    ("单测", ("unit", "test", "tdd")),
    ("测试", ("test", "testing", "tdd")),
    ("代码审查", ("code", "review")),
    ("审查", ("review", "audit")),
    ("排查", ("debug", "debugging", "diagnosis", "troubleshoot")),
    ("报错", ("error", "bug", "debug", "debugging")),
    ("排错", ("debug", "debugging", "bugfix")),
    ("调试", ("debug", "debugging")),
    ("重构", ("refactor", "refactoring", "cleanup")),
    ("性能", ("performance", "optimize", "profiling", "benchmark")),
    ("调优", ("tune", "tuning", "optimize", "balance")),
    ("敌人", ("enemy", "combat", "ai")),
    ("安全", ("security", "hardening", "audit")),
    ("审计", ("audit", "review", "security")),
    ("头脑风暴", ("brainstorm", "brainstorming", "idea", "refine")),
    ("需求", ("requirements", "interview", "plan", "planning")),
    ("界面", ("ui", "frontend", "interface", "layout")),
    ("布局", ("layout", "ui", "css", "design")),
    ("打包", ("build", "package", "bundle", "release")),
    ("发布", ("release", "publish", "deploy")),
    ("浏览器", ("browser", "playwright", "web")),
    ("逆向", ("reverse", "engineer", "api")),
    ("剪辑", ("video", "ffmpeg", "edit")),
    ("宣传片", ("video", "promo", "film", "shotcraft")),
)


@dataclass(frozen=True)
class ProjectContext:
    cwd: str
    project_root: str
    scopes: frozenset[str]
    local_skills: frozenset[str]


def infer_skill_scopes(
    name: str,
    category: str = "general",
    tags: list[str] | None = None,
    description: str = "",
    explicit_scopes: list[str] | None = None,
) -> list[str]:
    """Deterministically infer applicability scopes for a skill at index time.

    Empty list means the skill is universal (applies to any project/scene).
    """
    if explicit_scopes is not None:
        cleaned = sorted({str(s).strip().lower() for s in explicit_scopes if str(s).strip()})
        if "universal" in cleaned or "all" in cleaned:
            return []
        return cleaned

    scopes: set[str] = set()
    name_l = (name or "").strip().lower()
    cat_l = (category or "").strip().lower()

    for prefix, mapped in _NAME_PREFIX_SCOPES:
        if name_l.startswith(prefix):
            scopes.update(mapped)

    if cat_l in _CATEGORY_SCOPES:
        scopes.update(_CATEGORY_SCOPES[cat_l])

    # Catch clear platform-locked names/descriptions when category is generic
    desc_l = (description or "").lower()
    if "taptap" in name_l or desc_l.startswith("taptap"):
        scopes.add("taptap")
    if "remotion" in name_l:
        scopes.update(("remotion", "video"))
    if "electron" in name_l:
        scopes.add("electron")
    if "-react-" in name_l or "-nextjs-" in name_l:
        scopes.add("web-frontend")
    if "-game-" in name_l or name_l.endswith("-game"):
        scopes.add("game")

    return sorted(scopes)


def extract_query_scopes(query: str) -> frozenset[str]:
    """Detect platform/domain scopes explicitly mentioned in the user's query."""
    q_l = (query or "").lower()
    if not q_l:
        return frozenset()
    active: set[str] = set()
    for scope, keywords in _QUERY_SCOPE_KEYWORDS:
        for kw in keywords:
            if kw.isascii() and len(kw) <= 3:
                if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", q_l):
                    active.add(scope)
                    break
            elif kw in q_l:
                active.add(scope)
                break
    return frozenset(active)


def expand_bilingual_terms(query: str) -> list[str]:
    """Return English concept terms bridged from Chinese intent phrases in query."""
    q_l = (query or "").lower()
    extra: list[str] = []
    seen: set[str] = set()
    for phrase, en_terms in _BILINGUAL_INTENT_BRIDGE:
        if phrase in q_l:
            for t in en_terms:
                if t not in seen:
                    seen.add(t)
                    extra.append(t)
    return extra


def _find_project_root(start: Path) -> Path:
    """Walk up at most 3 levels to locate a repository/project root."""
    cur = start if start.is_dir() else start.parent
    markers = (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "project.godot", "game.project")
    candidate = cur
    for _ in range(4):
        if any((candidate / m).exists() for m in markers):
            return candidate
        if candidate.parent == candidate:
            break
        candidate = candidate.parent
    return cur


def detect_project_context(cwd: str | Path | None) -> ProjectContext | None:
    """Inspect top-level marker files in cwd/project root to infer active tech scopes (<1ms)."""
    if not cwd:
        return None
    raw_path = Path(str(cwd)).expanduser()
    try:
        if not raw_path.exists():
            return None
        resolved = raw_path.resolve()
    except OSError:
        return None

    root = _find_project_root(resolved)
    scopes: set[str] = set()
    local_skills: set[str] = set()

    # Check project-local skills in <root>/.agents/skills
    local_skills_dir = root / ".agents" / "skills"
    try:
        if local_skills_dir.is_dir():
            for child in local_skills_dir.iterdir():
                if not child.name.startswith(".") and (child.is_dir() or child.is_symlink()):
                    local_skills.add(child.name)
                    if "taptap" in child.name.lower():
                        scopes.update(("taptap", "game"))
                    if "lua" in child.name.lower():
                        scopes.update(("lua", "game"))
    except OSError:
        pass

    # Python
    if any((root / f).exists() for f in ("pyproject.toml", "setup.py", "requirements.txt", "Pipfile")):
        scopes.add("python")

    # Node / Electron / React / Remotion / Frontend
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        scopes.add("node")
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            deps: set[str] = set()
            for sec in ("dependencies", "devDependencies", "peerDependencies"):
                val = pkg.get(sec)
                if isinstance(val, dict):
                    deps.update(str(k).lower() for k in val.keys())
            if "electron" in deps or "electron-builder" in deps or "electron-vite" in deps:
                scopes.update(("electron", "web-frontend"))
            if any(d in deps for d in ("react", "next", "vue", "svelte", "vite", "tailwindcss", "@angular/core")):
                scopes.add("web-frontend")
            if "remotion" in deps or "@remotion/cli" in deps:
                scopes.update(("remotion", "video"))
            if "three" in deps or "@react-three/fiber" in deps:
                scopes.add("3d")
            if "typescript" in deps:
                scopes.add("typescript")
        except (OSError, json.JSONDecodeError):
            pass

    if (root / "tsconfig.json").is_file():
        scopes.add("typescript")

    # Rust / Bevy
    cargo_toml = root / "Cargo.toml"
    if cargo_toml.is_file():
        scopes.add("rust")
        try:
            txt = cargo_toml.read_text(encoding="utf-8", errors="replace")[:4096].lower()
            if "bevy" in txt:
                scopes.update(("bevy", "game"))
        except OSError:
            pass

    # Go
    if (root / "go.mod").is_file():
        scopes.add("go")

    # Game engines & platforms
    if (root / "project.godot").is_file():
        scopes.update(("godot", "game"))
    if (root / "Assets").is_dir() and (root / "ProjectSettings").is_dir():
        scopes.update(("unity", "game"))
    if (root / "game.project").is_file():
        scopes.update(("defold", "lua", "game"))
    if (root / "conf.lua").is_file() or (root / "main.lua").is_file():
        scopes.update(("love2d", "lua", "game"))
    if (root / "project.config.json").is_file():
        scopes.add("wechat")
    if (root / "Package.swift").is_file():
        scopes.add("macos")

    # Lightweight top-level extension check (never recurses)
    try:
        for entry in root.iterdir():
            name_l = entry.name.lower()
            if name_l.endswith(".lua"):
                scopes.update(("lua", "game"))
            elif name_l.endswith(".xcodeproj") or name_l.endswith(".xcworkspace"):
                scopes.add("macos")
            elif "taptap" in name_l:
                scopes.update(("taptap", "game"))
    except OSError:
        pass

    return ProjectContext(
        cwd=str(resolved),
        project_root=str(root),
        scopes=frozenset(scopes),
        local_skills=frozenset(local_skills),
    )


def is_skill_applicable(
    skill_name: str,
    skill_scopes: list[str] | tuple[str, ...] | set[str],
    active_scopes: frozenset[str],
    local_skills: frozenset[str] = frozenset(),
) -> bool:
    """Return True if a skill applies to the current project/query scene."""
    if not skill_scopes:
        return True
    if skill_name in local_skills:
        return True
    if not active_scopes:
        return False
    return bool(active_scopes.intersection(skill_scopes))
