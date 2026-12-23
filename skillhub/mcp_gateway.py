"""Level 2 MCP Aggregator Gateway: lazy-loading stdio & Streamable HTTP upstream MCP clients."""

from __future__ import annotations

import json
import os
import select
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"

SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "PWD",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
SAFE_ENV_PREFIXES: tuple[str, ...] = ("LC_", "XDG_")


def _build_subprocess_env(
    cfg: dict[str, Any],
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal safe environment for stdio MCP child processes.

    By default only copies safe OS/locale/proxy/cert variables, then explicitly
    forwards variables listed in `env_vars`/`pass_env` and overlays `env`.
    Set `inherit_env: true` on a server config to opt back into full inheritance.
    """
    source = os.environ if base_env is None else base_env
    if bool(cfg.get("inherit_env", False)):
        env = dict(source)
    else:
        env = {
            k: v
            for k, v in source.items()
            if k in SAFE_ENV_KEYS or k.startswith(SAFE_ENV_PREFIXES)
        }

    passthrough: list[Any] = []
    if isinstance(cfg.get("env_vars"), list):
        passthrough.extend(cfg["env_vars"])
    if isinstance(cfg.get("pass_env"), list):
        passthrough.extend(cfg["pass_env"])
    for raw_key in passthrough:
        key = str(raw_key).strip()
        if key and key in source:
            env[key] = source[key]

    for k, v in (cfg.get("env") or {}).items():
        env[str(k)] = str(v)
    return env


def _parse_sse_jsonrpc(raw_body: str, expected_id: int | None = None) -> dict[str, Any]:
    """Parse JSON-RPC payload from a Streamable HTTP text/event-stream response."""
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or joined == "[DONE]":
            return
        try:
            obj = json.loads(joined)
            if isinstance(obj, dict):
                messages.append(obj)
        except json.JSONDecodeError:
            pass

    for line in raw_body.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip():
            _flush()
    _flush()

    if expected_id is not None:
        for msg in messages:
            if msg.get("id") == expected_id:
                return msg
    if messages:
        return messages[-1]
    raise RuntimeError(f"无法从 SSE 响应中解析 JSON-RPC 消息: {raw_body[:200]}")


class StdioMCPClient:
    """Lazy persistent stdio JSON-RPC 2.0 client for a local upstream MCP server."""

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.cfg = cfg
        self.startup_timeout = float(cfg.get("startup_timeout") or 30.0)
        self.tool_timeout = float(cfg.get("tool_timeout") or 60.0)
        self.proc: subprocess.Popen[bytes] | None = None
        self._buf = bytearray()
        self._req_id = 0
        self._initialized = False

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _ensure_started(self, timeout: float = 30.0) -> None:
        if self.proc is not None and self.proc.poll() is None and self._initialized:
            return
        self.close()

        command = str(self.cfg.get("command") or "").strip()
        if not command:
            raise ValueError(f"stdio MCP {self.name} 缺少 command")
        args = [str(a) for a in self.cfg.get("args", [])]
        cwd = str(Path(str(self.cfg["cwd"])).expanduser()) if self.cfg.get("cwd") else None
        env = _build_subprocess_env(self.cfg)

        self.proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
            env=env,
            bufsize=0,
        )
        self._buf.clear()
        resp = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "local-skillhub-gateway", "version": "0.2.0"},
            },
            timeout=timeout,
        )
        if "error" in resp:
            self.close()
            raise RuntimeError(f"MCP {self.name} initialize 失败: {resp['error']}")
        self._notify("notifications/initialized", {})
        self._initialized = True

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            return
        payload = (json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()

    def _read_line(self, deadline: float, method: str, timeout: float) -> str:
        if self.proc is None or self.proc.stdout is None:
            raise RuntimeError(f"MCP {self.name} 进程未运行")
        fd = self.proc.stdout.fileno()
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                raw_line = bytes(self._buf[:nl])
                del self._buf[: nl + 1]
                return raw_line.decode("utf-8", errors="replace")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise TimeoutError(f"MCP {self.name} 调用 {method} 超时 ({timeout}s)")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                self.close()
                raise TimeoutError(f"MCP {self.name} 调用 {method} 超时 ({timeout}s)")
            chunk = os.read(fd, 4096)
            if not chunk:
                self.close()
                raise RuntimeError(f"MCP {self.name} 进程提前退出")
            self._buf.extend(chunk)

    def _request(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        if self.proc is None or self.proc.stdin is None or self.proc.stdout is None:
            raise RuntimeError(f"MCP {self.name} 进程未运行")
        req_id = self._next_id()
        payload = (
            json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()

        deadline = time.monotonic() + timeout
        while True:
            line = self._read_line(deadline, method, timeout).strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg

    def list_tools(self, timeout: float | None = None) -> list[dict[str, Any]]:
        t = self.startup_timeout if timeout is None else float(timeout)
        self._ensure_started(timeout=t)
        resp = self._request("tools/list", {}, timeout=t)
        if "error" in resp:
            raise RuntimeError(f"MCP {self.name} tools/list 失败: {resp['error']}")
        return list((resp.get("result") or {}).get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        t = self.tool_timeout if timeout is None else float(timeout)
        self._ensure_started(timeout=self.startup_timeout)
        resp = self._request("tools/call", {"name": tool_name, "arguments": arguments}, timeout=t)
        if "error" in resp:
            raise RuntimeError(f"MCP {self.name}/{tool_name} 调用失败: {resp['error']}")
        return dict(resp.get("result") or {})

    def close(self) -> None:
        self._initialized = False
        self._buf.clear()
        if self.proc is not None:
            for stream in (self.proc.stdin, self.proc.stdout):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
            self.proc = None


class HttpMCPClient:
    """Streamable HTTP / JSON-RPC 2.0 client for a remote upstream MCP server."""

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.cfg = cfg
        self.startup_timeout = float(cfg.get("startup_timeout") or 30.0)
        self.tool_timeout = float(cfg.get("tool_timeout") or 60.0)
        self.url = str(cfg.get("url") or "").strip()
        if not self.url:
            raise ValueError(f"HTTP MCP {name} 缺少 url")
        self._req_id = 0
        self._session_id: str | None = None
        self._initialized = False

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _post(self, payload: dict[str, Any], timeout: float = 30.0, expect_response: bool = True) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "local-skillhub-gateway/0.2.0",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        for k, v in (self.cfg.get("headers") or {}).items():
            headers[str(k)] = str(v)

        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid
                if not expect_response or resp.status == 202:
                    return {}
                ctype = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return {}
                if "text/event-stream" in ctype or raw.lstrip().startswith(("event:", "data:")):
                    return _parse_sse_jsonrpc(raw, expected_id=payload.get("id"))
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 404, 410):
                self._initialized = False
                self._session_id = None
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"HTTP MCP {self.name} 返回 {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"无法连接 HTTP MCP {self.name} ({self.url}): {exc.reason}") from exc

    def _ensure_initialized(self, timeout: float = 30.0) -> None:
        if self._initialized:
            return
        req_id = self._next_id()
        resp = self._post(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "local-skillhub-gateway", "version": "0.2.0"},
                },
            },
            timeout=timeout,
        )
        if "error" in resp:
            raise RuntimeError(f"HTTP MCP {self.name} initialize 失败: {resp['error']}")
        try:
            self._post(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                timeout=min(timeout, 10.0),
                expect_response=False,
            )
        except Exception:
            pass
        self._initialized = True

    def list_tools(self, timeout: float | None = None) -> list[dict[str, Any]]:
        t = self.startup_timeout if timeout is None else float(timeout)
        self._ensure_initialized(timeout=t)
        req_id = self._next_id()
        resp = self._post(
            {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}},
            timeout=t,
        )
        if "error" in resp:
            raise RuntimeError(f"HTTP MCP {self.name} tools/list 失败: {resp['error']}")
        return list((resp.get("result") or {}).get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        t = self.tool_timeout if timeout is None else float(timeout)
        self._ensure_initialized(timeout=self.startup_timeout)
        req_id = self._next_id()
        resp = self._post(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            timeout=t,
        )
        if "error" in resp:
            raise RuntimeError(f"HTTP MCP {self.name}/{tool_name} 调用失败: {resp['error']}")
        return dict(resp.get("result") or {})

    def close(self) -> None:
        self._initialized = False
        self._session_id = None


class MCPGateway:
    """Manages lazy connections to registered upstream MCP servers."""

    def __init__(self) -> None:
        self._clients: dict[str, StdioMCPClient | HttpMCPClient] = {}

    def get_client(self, name: str, cfg: dict[str, Any]) -> StdioMCPClient | HttpMCPClient:
        existing = self._clients.get(name)
        if existing is not None:
            if existing.cfg == cfg:
                return existing
            existing.close()
        transport = str(cfg.get("transport") or ("http" if cfg.get("url") else "stdio")).lower()
        client: StdioMCPClient | HttpMCPClient
        if transport in ("http", "sse", "remote"):
            client = HttpMCPClient(name, cfg)
        else:
            client = StdioMCPClient(name, cfg)
        self._clients[name] = client
        return client

    def close_all(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()
