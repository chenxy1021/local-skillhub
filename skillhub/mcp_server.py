"""Pure-stdlib stdio JSON-RPC 2.0 MCP Server + Level 2 Aggregator Gateway for local-skillhub."""

from __future__ import annotations

import atexit
import json
import sys
from pathlib import Path
from typing import Any

from skillhub import __version__
from skillhub.config import load_manifest, resolve_skills_root
from skillhub.db import (
    compute_stats,
    count_cached_mcp_tools,
    get_indexed_skill,
    list_indexed_skills,
    log_telemetry,
    open_db,
    rebuild_index,
    search_mcp_tools_db,
    upsert_mcp_tools,
)
from skillhub.mcp_gateway import MCPGateway
from skillhub.mcp_sync import _applies_to_client
from skillhub.parser import scan_all_skills
from skillhub.search import search_skills

PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "search_skills",
        "description": (
            "Search local skills in ~/.agents/skills (SSOT) using hybrid FTS5 + CJK search. "
            "Call this before using specialized workflows, local CLIs, or platform integrations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Task description or keywords (Chinese or English)."},
                "agent": {"type": "string", "description": "Calling agent name (e.g., claude, codex, gemini, pi, opencode)."},
                "limit": {"type": "integer", "description": "Max candidates to return (1-15, default 5).", "default": 5},
                "cwd": {"type": "string", "description": "Current project working directory for context-aware skill applicability filtering (optional)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "load_skill",
        "description": (
            "Load the full SKILL.md instructions and file listing for a specific skill by name. "
            "Automatically logs usage telemetry."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact skill name from search_skills or list_skills."},
                "agent": {"type": "string", "description": "Calling agent name."},
                "query": {"type": "string", "description": "Optional task query that triggered this load."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "list_skills",
        "description": "List all indexed local skills (name, tier, category, one-line description).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "Filter by agent name (optional)."},
                "category": {"type": "string", "description": "Filter by category (optional)."},
            },
        },
    },
    {
        "name": "list_mcp_servers",
        "description": "List all upstream MCP servers managed by the local-skillhub gateway without connecting to them.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "Calling agent name (optional)."},
            },
        },
    },
    {
        "name": "search_mcp_tools",
        "description": (
            "Search tools across all registered upstream MCP servers (lazy-loading their tool catalogs into cache). "
            "Returns matching tool names, descriptions, and inputSchemas for use with call_mcp_tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What tool capability you need (Chinese or English)."},
                "server": {"type": "string", "description": "Optional upstream MCP server name filter."},
                "agent": {"type": "string", "description": "Calling agent name."},
                "limit": {"type": "integer", "description": "Max tools to return (default 8).", "default": 8},
                "refresh": {"type": "boolean", "description": "Force re-fetching tools/list from upstream MCPs.", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "call_mcp_tool",
        "description": (
            "Invoke a tool on an upstream MCP server through the local-skillhub gateway (lazy connection + telemetry). "
            "Use search_mcp_tools first to discover the server, tool name, and inputSchema."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Upstream MCP server name from list_mcp_servers/search_mcp_tools."},
                "tool": {"type": "string", "description": "Exact tool name on that server."},
                "arguments": {"type": "object", "description": "JSON arguments matching the tool's inputSchema.", "default": {}},
                "agent": {"type": "string", "description": "Calling agent name."},
            },
            "required": ["server", "tool"],
        },
    },
    {
        "name": "skill_stats",
        "description": "Return skill and MCP tool usage statistics, top loaded skills, and unused skills.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "Lookback window in days (default 30).", "default": 30},
            },
        },
    },
]


class SkillHubMCPServer:
    def __init__(self, skills_root: Path | None = None) -> None:
        self.skills_root = resolve_skills_root(skills_root)
        self.conn = open_db(self.skills_root)
        self.gateway = MCPGateway()
        atexit.register(self.gateway.close_all)
        # Ensure index is populated on startup
        if self.conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0:
            manifest = load_manifest(self.skills_root)
            records = scan_all_skills(self.skills_root, manifest)
            rebuild_index(self.conn, records)

    def close(self) -> None:
        self.gateway.close_all()
        self.conn.close()

    def _get_allowed_mcp_servers(self, agent: str) -> dict[str, dict[str, Any]]:
        manifest = load_manifest(self.skills_root)
        servers = manifest.get("mcp_servers", {})
        result: dict[str, dict[str, Any]] = {}
        for name, cfg in sorted(servers.items()):
            if not cfg.get("enabled", True):
                continue
            if agent and agent not in ("all", "unknown"):
                if not _applies_to_client(cfg, agent):
                    continue
            result[name] = cfg
        return result

    def refresh_mcp_catalog(
        self,
        servers: dict[str, dict[str, Any]],
        force: bool = False,
    ) -> dict[str, str]:
        """Lazily populate mcp_tools cache for any uncached (or forced) upstream servers."""
        cached_counts = count_cached_mcp_tools(self.conn)
        errors: dict[str, str] = {}
        for s_name, cfg in servers.items():
            if not force and cached_counts.get(s_name, 0) > 0:
                continue
            try:
                client = self.gateway.get_client(s_name, cfg)
                tools = client.list_tools()
                upsert_mcp_tools(self.conn, s_name, tools)
            except Exception as exc:
                errors[s_name] = str(exc)
        return errors

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and must not receive a response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return self._ok(
                    req_id,
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "local-skillhub", "version": __version__},
                    },
                )
            if method == "ping":
                return self._ok(req_id, {})
            if method == "tools/list":
                return self._ok(req_id, {"tools": TOOLS_SPEC})
            if method == "tools/call":
                tool_name = params.get("name", "")
                arguments = params.get("arguments") or {}
                result = self._call_tool(tool_name, arguments)
                return self._ok(req_id, result)
            return self._err(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            return self._err(req_id, -32000, str(exc))

    def _call_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "search_skills":
            query = str(args.get("query") or "")
            agent = str(args.get("agent") or "unknown")
            limit = int(args.get("limit") or 5)
            cwd = args.get("cwd")
            hits = search_skills(self.conn, query=query, agent=agent, limit=limit, cwd=cwd)
            log_telemetry(
                self.conn,
                event_type="search",
                agent=agent,
                query=query,
                candidates=[h["name"] for h in hits],
            )
            payload = {"query": query, "count": len(hits), "results": hits}
            return self._text_result(json.dumps(payload, ensure_ascii=False, indent=2))

        if tool_name == "load_skill":
            name = str(args.get("name") or "").strip()
            agent = str(args.get("agent") or "unknown")
            query = str(args.get("query") or "")
            item = get_indexed_skill(self.conn, name)
            if not item:
                return self._text_result(
                    json.dumps({"error": f"Skill not found: {name}"}, ensure_ascii=False),
                    is_error=True,
                )
            skill_md = Path(item["skill_md_path"])
            skill_dir = Path(item["path"])
            try:
                content = skill_md.read_text(encoding="utf-8", errors="replace")
                siblings = sorted(
                    p.name for p in skill_dir.iterdir() if p.name != "SKILL.md" and not p.name.startswith(".")
                )[:30]
            except OSError as exc:
                return self._text_result(
                    json.dumps({"error": f"Unable to read {skill_md}: {exc}"}, ensure_ascii=False),
                    is_error=True,
                )
            log_telemetry(
                self.conn,
                event_type="load",
                agent=agent,
                query=query,
                skill_name=item["name"],
            )
            header = (
                f"# Skill: {item['name']}\n"
                f"- Path: {item['path']}\n"
                f"- Tier: {item['tier']} | Version: {item['version'] or 'n/a'}\n"
                f"- Companion files: {', '.join(siblings) if siblings else 'none'}\n\n"
            )
            return self._text_result(header + content)

        if tool_name == "list_skills":
            agent = str(args.get("agent") or "all")
            category = args.get("category")
            items = list_indexed_skills(self.conn, agent=agent, category=category)
            summary = [
                {
                    "name": i["name"],
                    "tier": i["tier"],
                    "category": i["category"],
                    "description": i["description"],
                }
                for i in items
            ]
            return self._text_result(json.dumps({"count": len(summary), "skills": summary}, ensure_ascii=False, indent=2))

        if tool_name == "list_mcp_servers":
            agent = str(args.get("agent") or "all")
            allowed = self._get_allowed_mcp_servers(agent)
            cached = count_cached_mcp_tools(self.conn)
            items = [
                {
                    "name": name,
                    "transport": cfg.get("transport") or ("http" if cfg.get("url") else "stdio"),
                    "target": cfg.get("url") or cfg.get("command", ""),
                    "cached_tools": cached.get(name, 0),
                }
                for name, cfg in allowed.items()
            ]
            return self._text_result(json.dumps({"count": len(items), "servers": items}, ensure_ascii=False, indent=2))

        if tool_name == "search_mcp_tools":
            query = str(args.get("query") or "")
            server_filter = str(args.get("server") or "").strip() or None
            agent = str(args.get("agent") or "unknown")
            limit = int(args.get("limit") or 8)
            refresh = bool(args.get("refresh", False))

            allowed = self._get_allowed_mcp_servers(agent)
            if server_filter:
                if server_filter not in allowed:
                    return self._text_result(
                        json.dumps({"error": f"MCP server not found or not enabled: {server_filter}"}, ensure_ascii=False),
                        is_error=True,
                    )
                to_refresh = {server_filter: allowed[server_filter]}
            else:
                to_refresh = allowed

            errors = self.refresh_mcp_catalog(to_refresh, force=refresh)
            hits = search_mcp_tools_db(
                self.conn,
                query=query,
                allowed_servers=set(allowed.keys()),
                server_filter=server_filter,
                limit=limit,
            )
            log_telemetry(
                self.conn,
                event_type="mcp_search",
                agent=agent,
                query=query,
                candidates=[f"{h['server']}/{h['tool']}" for h in hits],
            )
            payload: dict[str, Any] = {"query": query, "count": len(hits), "results": hits}
            if errors:
                payload["refresh_errors"] = errors
            return self._text_result(json.dumps(payload, ensure_ascii=False, indent=2))

        if tool_name == "call_mcp_tool":
            server_name = str(args.get("server") or "").strip()
            target_tool = str(args.get("tool") or "").strip()
            tool_args = args.get("arguments") or {}
            agent = str(args.get("agent") or "unknown")
            if not isinstance(tool_args, dict):
                return self._text_result("arguments must be a JSON object", is_error=True)

            allowed = self._get_allowed_mcp_servers(agent)
            if server_name not in allowed:
                return self._text_result(
                    json.dumps({"error": f"MCP server not found or not enabled: {server_name}"}, ensure_ascii=False),
                    is_error=True,
                )
            try:
                client = self.gateway.get_client(server_name, allowed[server_name])
                upstream_res = client.call_tool(target_tool, tool_args)
            except Exception as exc:
                return self._text_result(
                    json.dumps({"error": str(exc)}, ensure_ascii=False),
                    is_error=True,
                )
            log_telemetry(
                self.conn,
                event_type="mcp_call",
                agent=agent,
                skill_name=f"mcp:{server_name}/{target_tool}",
            )
            if isinstance(upstream_res, dict) and isinstance(upstream_res.get("content"), list):
                return upstream_res
            return self._text_result(json.dumps(upstream_res, ensure_ascii=False, indent=2))

        if tool_name == "skill_stats":
            days = int(args.get("days") or 30)
            stats = compute_stats(self.conn, days=days, unused_days=days)
            return self._text_result(json.dumps(stats, ensure_ascii=False, indent=2))

        return self._text_result(f"Unknown tool: {tool_name}", is_error=True)

    @staticmethod
    def _text_result(text: str, is_error: bool = False) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def run_stdio_server(skills_root: Path | None = None) -> int:
    """Run newline-delimited JSON-RPC 2.0 MCP loop on stdin/stdout."""
    server = SkillHubMCPServer(skills_root=skills_root)
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = server._err(None, -32700, f"Parse error: {exc}")
                sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue
            if not isinstance(msg, dict):
                continue
            resp = server.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        server.close()
    return 0
