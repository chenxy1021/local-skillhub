"""Unified MCP server registry and safe multi-client sync (JSON + TOML)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None  # type: ignore[assignment]

from skillhub.config import atomic_write_text, load_manifest, save_manifest

TOML_BEGIN = "# >>> skillhub:mcp:begin >>>"
TOML_END = "# <<< skillhub:mcp:end <<<"
TOML_BLOCK_RE = re.compile(
    rf"{re.escape(TOML_BEGIN)}.*?{re.escape(TOML_END)}",
    re.DOTALL,
)
SAFE_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,64}$")

DEFAULT_MCP_CLIENTS: list[dict[str, Any]] = [
    {
        "name": "claude",
        "config_file": "~/.claude.json",
        "format": "json",
        "root_key": "mcpServers",
        "remote_mode": "url",
        "strip_env_keys": [],
    },
    {
        "name": "codex",
        "config_file": "~/.codex/config.toml",
        "format": "toml",
        "root_key": "mcp_servers",
        "remote_mode": "url",
        "strip_env_keys": [],
    },
    {
        "name": "gemini",
        "config_file": "~/.gemini/settings.json",
        "format": "json",
        "root_key": "mcpServers",
        "remote_mode": "httpUrl",
        "strip_env_keys": ["PYTHONPATH"],
    },
    {
        "name": "opencode",
        "config_file": "~/.config/opencode/opencode.json",
        "format": "json",
        "root_key": "mcp",
        "remote_mode": "opencode",
        "strip_env_keys": [],
    },
]


def _validate_server_name(name: str) -> str:
    if not SAFE_SERVER_NAME_RE.match(name):
        raise ValueError(f"非法 MCP 服务名: {name!r}（仅允许字母、数字、点、下划线、短横线）")
    return name


def _applies_to_client(server_cfg: dict[str, Any], client_name: str) -> bool:
    if not server_cfg.get("enabled", True):
        return False
    agents = server_cfg.get("agents") or ["all"]
    lowered = [str(a).lower() for a in agents]
    return "all" in lowered or client_name.lower() in lowered


def _build_json_entry(server_cfg: dict[str, Any], client_cfg: dict[str, Any]) -> dict[str, Any]:
    transport = str(server_cfg.get("transport") or ("http" if server_cfg.get("url") else "stdio")).lower()
    remote_mode = str(client_cfg.get("remote_mode") or "url")
    strip_keys = {str(k) for k in client_cfg.get("strip_env_keys", [])}

    if transport in ("http", "sse", "remote"):
        url = str(server_cfg["url"])
        if remote_mode == "httpUrl":
            return {"httpUrl": url}
        if remote_mode == "opencode":
            return {"type": "remote", "url": url, "enabled": True}
        if remote_mode == "mcp-remote":
            return {"command": "npx", "args": ["-y", "mcp-remote", url]}
        return {"type": "http", "url": url}

    # stdio server
    cmd = str(server_cfg["command"])
    args = [str(a) for a in server_cfg.get("args", [])]
    env = {str(k): str(v) for k, v in (server_cfg.get("env") or {}).items() if str(k) not in strip_keys}
    cwd = server_cfg.get("cwd")

    if remote_mode == "opencode":
        entry: dict[str, Any] = {"type": "local", "command": [cmd, *args], "enabled": True}
        if env:
            entry["environment"] = env
        return entry

    entry = {"command": cmd, "args": args}
    if cwd:
        entry["cwd"] = str(cwd)
    if env:
        entry["env"] = env
    return entry


def _toml_key(key: str) -> str:
    if re.match(r"^[A-Za-z0-9_-]+$", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(x) for x in val) + "]"
    return json.dumps(str(val), ensure_ascii=False)


def _render_toml_server(root_key: str, name: str, server_cfg: dict[str, Any], client_cfg: dict[str, Any]) -> str:
    transport = str(server_cfg.get("transport") or ("http" if server_cfg.get("url") else "stdio")).lower()
    strip_keys = {str(k) for k in client_cfg.get("strip_env_keys", [])}
    header = f"[{_toml_key(root_key)}.{_toml_key(name)}]"
    lines = [header]

    if transport in ("http", "sse", "remote"):
        lines.append(f"url = {_toml_val(server_cfg['url'])}")
        return "\n".join(lines)

    lines.append(f"command = {_toml_val(server_cfg['command'])}")
    args = [str(a) for a in server_cfg.get("args", [])]
    if args:
        lines.append(f"args = {_toml_val(args)}")
    if server_cfg.get("cwd"):
        lines.append(f"cwd = {_toml_val(server_cfg['cwd'])}")
    env = {str(k): str(v) for k, v in (server_cfg.get("env") or {}).items() if str(k) not in strip_keys}
    if env:
        lines.append("")
        lines.append(f"[{_toml_key(root_key)}.{_toml_key(name)}.env]")
        for k, v in sorted(env.items()):
            lines.append(f"{_toml_key(k)} = {_toml_val(v)}")
    return "\n".join(lines)


def add_mcp_server(
    skills_root: Path,
    name: str,
    url: str | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    env_vars: list[str] | None = None,
    headers: dict[str, str] | None = None,
    startup_timeout: float | None = None,
    tool_timeout: float | None = None,
    agents: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Register or update an MCP server in skillhub.json."""
    _validate_server_name(name)
    if bool(url) == bool(command):
        raise ValueError("必须且只能指定 --url（远程 MCP）或 --command（本地 stdio MCP）之一")

    manifest = load_manifest(skills_root)
    servers = manifest.setdefault("mcp_servers", {})
    entry: dict[str, Any] = {
        "name": name,
        "transport": "http" if url else "stdio",
        "agents": agents or ["all"],
        "enabled": bool(enabled),
    }
    if url:
        entry["url"] = url.strip()
        if headers:
            entry["headers"] = dict(headers)
    else:
        entry["command"] = str(command).strip()
        entry["args"] = list(args or [])
        if cwd:
            entry["cwd"] = cwd
        if env:
            entry["env"] = dict(env)
        if env_vars:
            entry["env_vars"] = [str(v) for v in env_vars]
    if startup_timeout is not None:
        entry["startup_timeout"] = float(startup_timeout)
    if tool_timeout is not None:
        entry["tool_timeout"] = float(tool_timeout)

    servers[name] = entry
    save_manifest(skills_root, manifest)
    return entry


def remove_mcp_server(skills_root: Path, name: str) -> dict[str, Any]:
    """Remove an MCP server from skillhub.json."""
    _validate_server_name(name)
    manifest = load_manifest(skills_root)
    servers = manifest.setdefault("mcp_servers", {})
    if name not in servers:
        raise FileNotFoundError(f"未找到 MCP 服务: {name}")
    removed = servers.pop(name)
    save_manifest(skills_root, manifest)
    return removed


def sync_mcp_all(skills_root: Path, dry_run: bool = False) -> dict[str, Any]:
    """Sync managed mcp_servers from skillhub.json into configured client config files."""
    manifest = load_manifest(skills_root)
    servers: dict[str, dict[str, Any]] = manifest.get("mcp_servers", {})
    clients: list[dict[str, Any]] = manifest.get("mcp_clients") or [dict(c) for c in DEFAULT_MCP_CLIENTS]
    report: dict[str, Any] = {"dry_run": dry_run, "servers_count": len(servers), "clients": []}

    for client_cfg in clients:
        c_name = str(client_cfg.get("name", "unknown"))
        cfg_path = Path(str(client_cfg.get("config_file", ""))).expanduser()
        fmt = str(client_cfg.get("format", "json")).lower()
        root_key = str(client_cfg.get("root_key", "mcpServers"))

        if not cfg_path.exists():
            report["clients"].append({"client": c_name, "path": str(cfg_path), "action": "skipped_missing"})
            continue

        try:
            old_text = cfg_path.read_text(encoding="utf-8")
        except PermissionError:
            report["clients"].append({"client": c_name, "path": str(cfg_path), "action": "permission_denied"})
            continue

        if fmt == "json":
            try:
                data = json.loads(old_text) if old_text.strip() else {}
                if not isinstance(data, dict):
                    raise ValueError("JSON 根节点不是对象")
            except Exception as exc:
                report["clients"].append(
                    {"client": c_name, "path": str(cfg_path), "action": "error_invalid_json", "error": str(exc)}
                )
                continue

            section = data.get(root_key)
            if section is None:
                section = {}
                data[root_key] = section
            if not isinstance(section, dict):
                report["clients"].append(
                    {"client": c_name, "path": str(cfg_path), "action": "error_invalid_section"}
                )
                continue

            changed_names: list[str] = []
            for s_name, s_cfg in sorted(servers.items()):
                if _applies_to_client(s_cfg, c_name):
                    new_entry = _build_json_entry(s_cfg, client_cfg)
                    if section.get(s_name) != new_entry:
                        section[s_name] = new_entry
                        changed_names.append(s_name)
                else:
                    if s_name in section:
                        del section[s_name]
                        changed_names.append(f"-{s_name}")

            if not changed_names:
                report["clients"].append({"client": c_name, "path": str(cfg_path), "action": "unchanged"})
                continue

            new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            if not dry_run:
                atomic_write_text(cfg_path, new_text)
            report["clients"].append(
                {
                    "client": c_name,
                    "path": str(cfg_path),
                    "action": "would_update" if dry_run else "updated",
                    "changes": changed_names,
                }
            )

        elif fmt == "toml":
            if tomllib is None:
                report["clients"].append(
                    {"client": c_name, "path": str(cfg_path), "action": "error_python_too_old", "error": "TOML sync requires Python 3.11+ (tomllib)"}
                )
                continue
            # Parse unmanaged part of TOML first to avoid duplicate table keys
            unmanaged_text = TOML_BLOCK_RE.sub("", old_text)
            try:
                unmanaged_doc = tomllib.loads(unmanaged_text) if unmanaged_text.strip() else {}
            except Exception as exc:
                report["clients"].append(
                    {"client": c_name, "path": str(cfg_path), "action": "error_invalid_toml", "error": str(exc)}
                )
                continue

            existing_manual = set((unmanaged_doc.get(root_key) or {}).keys())
            blocks: list[str] = []
            conflicts: list[str] = []
            applied: list[str] = []
            for s_name, s_cfg in sorted(servers.items()):
                if not _applies_to_client(s_cfg, c_name):
                    continue
                if s_name in existing_manual:
                    conflicts.append(s_name)
                    continue
                blocks.append(_render_toml_server(root_key, s_name, s_cfg, client_cfg))
                applied.append(s_name)

            managed_section = (
                f"{TOML_BEGIN}\n" + "\n\n".join(blocks) + f"\n{TOML_END}"
                if blocks
                else f"{TOML_BEGIN}\n{TOML_END}"
            )
            if TOML_BLOCK_RE.search(old_text):
                new_text = TOML_BLOCK_RE.sub(lambda _: managed_section, old_text, count=1)
            else:
                sep = "\n\n" if old_text and not old_text.endswith("\n\n") else ("\n" if old_text and not old_text.endswith("\n") else "")
                new_text = f"{old_text}{sep}{managed_section}\n"

            # Verify syntactic validity before writing
            try:
                tomllib.loads(new_text)
            except Exception as exc:
                report["clients"].append(
                    {"client": c_name, "path": str(cfg_path), "action": "error_generated_toml", "error": str(exc)}
                )
                continue

            if new_text == old_text:
                entry_rep: dict[str, Any] = {"client": c_name, "path": str(cfg_path), "action": "unchanged"}
                if conflicts:
                    entry_rep["skipped_existing_manual"] = conflicts
                report["clients"].append(entry_rep)
                continue

            if not dry_run:
                atomic_write_text(cfg_path, new_text)
            entry_rep = {
                "client": c_name,
                "path": str(cfg_path),
                "action": "would_update" if dry_run else "updated",
                "applied": applied,
            }
            if conflicts:
                entry_rep["skipped_existing_manual"] = conflicts
            report["clients"].append(entry_rep)

        else:
            report["clients"].append(
                {"client": c_name, "path": str(cfg_path), "action": f"unsupported_format:{fmt}"}
            )

    return report
