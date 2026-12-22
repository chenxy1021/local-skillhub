"""Unit and integration tests for local-skillhub."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from skillhub.config import load_manifest, save_manifest
from skillhub.db import compute_stats, open_db, rebuild_index
from skillhub.lifecycle import install_skill, remove_skill
from skillhub.mcp_server import SkillHubMCPServer
from skillhub.parser import parse_frontmatter, scan_all_skills
from skillhub.search import search_skills
from skillhub.sync import BEGIN_MARKER, END_MARKER, sync_all


class SkillHubTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="skillhub-test-")
        self.root = Path(self._tmp.name) / "skills"
        self.root.mkdir(parents=True)

        self._make_skill(
            "ffmpeg-skill",
            '---\nname: ffmpeg-skill\nversion: 1.0.0\ndescription: "本地 FFmpeg 剪辑、字幕、响度与转码"\n---\n# FFmpeg\nCut and edit videos.\n',
        )
        self._make_skill(
            "taptap-app-edit",
            '---\nname: taptap-app-edit\nversion: 1.1.0\ndescription: "TapTap 游戏发版、带包上架、提审与资料编辑"\n---\n# TapTap\nManage releases.\n',
        )
        self._make_skill(
            "impeccable",
            '---\nname: impeccable\ndescription: "Frontend UI design, polish, audit, and layout refinement"\n---\n# Impeccable\nUI engineering.\n',
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_skill(self, name: str, content: str) -> Path:
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(content, encoding="utf-8")
        return d

    def test_frontmatter_parsing(self) -> None:
        meta, body = parse_frontmatter(
            '---\nname: demo\ndescription: "hello \\"world\\""\ntags: [a, b]\n---\nBody text\n'
        )
        self.assertEqual(meta["name"], "demo")
        self.assertEqual(meta["description"], 'hello "world"')
        self.assertEqual(meta["tags"], ["a", "b"])
        self.assertIn("Body text", body)

    def test_hybrid_search_cjk_and_english_and_fts_safety(self) -> None:
        manifest = load_manifest(self.root)
        records = scan_all_skills(self.root, manifest)
        conn = open_db(self.root)
        try:
            rebuild_index(conn, records)

            # Chinese query
            hits_cn = search_skills(conn, "剪辑字幕视频", limit=3)
            self.assertGreaterEqual(len(hits_cn), 1)
            self.assertEqual(hits_cn[0]["name"], "ffmpeg-skill")

            # Mixed query
            hits_tap = search_skills(conn, "TapTap 发版 提审", limit=3)
            self.assertEqual(hits_tap[0]["name"], "taptap-app-edit")

            # English query
            hits_en = search_skills(conn, "frontend UI polish", limit=3)
            self.assertEqual(hits_en[0]["name"], "impeccable")

            # FTS5 hostile operator input must not raise OperationalError
            hits_hostile = search_skills(conn, 'AND OR NOT "unclosed: (foo*) ^bar -baz', limit=3)
            self.assertIsInstance(hits_hostile, list)
        finally:
            conn.close()

    def test_sync_marker_block_idempotent(self) -> None:
        inst_file = Path(self._tmp.name) / "CLAUDE.md"
        inst_file.write_text("# My Personal Rules\n\nKeep code clean.\n", encoding="utf-8")

        manifest = load_manifest(self.root)
        manifest["agents"] = [
            {
                "name": "claude",
                "instruction_file": str(inst_file),
                "skills_dir": None,
                "sync_pinned_symlinks": False,
            }
        ]
        records = scan_all_skills(self.root, manifest)

        # Dry run should not modify file
        dry = sync_all(self.root, manifest, records, dry_run=True, write_skills_md=True)
        self.assertEqual(dry["instructions"][0]["action"], "would_update")
        self.assertNotIn(BEGIN_MARKER, inst_file.read_text(encoding="utf-8"))

        # Real sync inserts block once while preserving personal rules
        res1 = sync_all(self.root, manifest, records, dry_run=False, write_skills_md=True)
        self.assertEqual(res1["instructions"][0]["action"], "updated")
        txt1 = inst_file.read_text(encoding="utf-8")
        self.assertIn("# My Personal Rules", txt1)
        self.assertIn(BEGIN_MARKER, txt1)
        self.assertIn(END_MARKER, txt1)
        self.assertTrue((self.root / "SKILLS.md").exists())

        # Second sync is a no-op
        res2 = sync_all(self.root, manifest, records, dry_run=False, write_skills_md=True)
        self.assertEqual(res2["instructions"][0]["action"], "unchanged")
        self.assertEqual(res2["skills_md"], "unchanged")

    def test_install_and_remove_local_skill(self) -> None:
        src = Path(self._tmp.name) / "ext-src" / "my-new-skill"
        src.mkdir(parents=True)
        (src / "SKILL.md").write_text("---\nname: my-new-skill\ndescription: Custom tool\n---\nHello\n", encoding="utf-8")

        entry = install_skill(self.root, str(src), tier="pinned")
        self.assertEqual(entry["name"], "my-new-skill")
        self.assertTrue((self.root / "my-new-skill" / "SKILL.md").is_file())

        rem = remove_skill(self.root, "my-new-skill")
        self.assertTrue(rem["removed_fs"])
        self.assertFalse((self.root / "my-new-skill").exists())

    def test_mcp_server_and_telemetry(self) -> None:
        server = SkillHubMCPServer(skills_root=self.root)
        try:
            init_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "local-skillhub")

            # Notification must return None
            self.assertIsNone(server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

            # Search via MCP
            search_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "search_skills", "arguments": {"query": "发版 提审", "agent": "claude"}},
                }
            )
            payload = json.loads(search_resp["result"]["content"][0]["text"])
            self.assertEqual(payload["results"][0]["name"], "taptap-app-edit")

            # Load via MCP
            load_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "load_skill", "arguments": {"name": "taptap-app-edit", "agent": "claude"}},
                }
            )
            self.assertFalse(load_resp["result"]["isError"])
            self.assertIn("Manage releases.", load_resp["result"]["content"][0]["text"])

            # Telemetry stats should reflect 1 search and 1 load
            stats = compute_stats(server.conn, days=30, unused_days=30)
            self.assertEqual(stats["searches"], 1)
            self.assertEqual(stats["loads"], 1)
            self.assertEqual(stats["top_loaded"][0]["name"], "taptap-app-edit")
            self.assertIn("impeccable", stats["unused_skills"])
        finally:
            server.close()

    def test_check_updates_deduplicates_shared_repo(self) -> None:
        from unittest.mock import patch
        from skillhub.lifecycle import check_updates

        manifest = load_manifest(self.root)
        manifest["skills"] = {
            "s1": {"name": "s1", "source_type": "git", "source_url": "file:///tmp/mono.git", "commit": "aaa111"},
            "s2": {"name": "s2", "source_type": "git", "source_url": "file:///tmp/mono.git", "commit": "bbb222"},
            "s3": {"name": "s3", "source_type": "git", "source_url": "file:///tmp/mono.git", "commit": "aaa111"},
        }
        save_manifest(self.root, manifest)

        with patch("skillhub.lifecycle._run_git", return_value="aaa111\tHEAD") as mock_git:
            res = check_updates(self.root)

        self.assertEqual(mock_git.call_count, 1)
        by_name = {r["name"]: r["status"] for r in res}
        self.assertEqual(by_name, {"s1": "up_to_date", "s2": "update_available", "s3": "up_to_date"})

    def test_mcp_sync_json_and_toml_with_manual_conflict_guard(self) -> None:
        import tomllib
        from skillhub.mcp_sync import add_mcp_server, sync_mcp_all

        claude_json = Path(self._tmp.name) / "claude.json"
        claude_json.write_text(json.dumps({"mcpServers": {"existing": {"command": "echo"}}}), encoding="utf-8")

        gemini_json = Path(self._tmp.name) / "gemini.json"
        gemini_json.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

        codex_toml = Path(self._tmp.name) / "config.toml"
        codex_toml.write_text('[mcp_servers.manual_one]\ncommand = "echo"\n', encoding="utf-8")

        manifest = load_manifest(self.root)
        manifest["mcp_clients"] = [
            {"name": "claude", "config_file": str(claude_json), "format": "json", "root_key": "mcpServers", "remote_mode": "url", "strip_env_keys": []},
            {"name": "gemini", "config_file": str(gemini_json), "format": "json", "root_key": "mcpServers", "remote_mode": "httpUrl", "strip_env_keys": ["PYTHONPATH"]},
            {"name": "codex", "config_file": str(codex_toml), "format": "toml", "root_key": "mcp_servers", "remote_mode": "url", "strip_env_keys": []},
        ]
        save_manifest(self.root, manifest)

        add_mcp_server(self.root, "remote-docs", url="file:///tmp/mcp-docs")
        add_mcp_server(self.root, "manual_one", command="python3", args=["-m", "demo"], env={"PYTHONPATH": "/x", "FOO": "1"})

        dry = sync_mcp_all(self.root, dry_run=True)
        self.assertTrue(dry["dry_run"])

        res = sync_mcp_all(self.root, dry_run=False)
        by_client = {c["client"]: c for c in res["clients"]}
        self.assertEqual(by_client["claude"]["action"], "updated")
        self.assertEqual(by_client["gemini"]["action"], "updated")
        self.assertEqual(by_client["codex"]["action"], "updated")
        self.assertEqual(by_client["codex"]["skipped_existing_manual"], ["manual_one"])

        # Gemini must strip PYTHONPATH and use httpUrl for remote
        g_data = json.loads(gemini_json.read_text(encoding="utf-8"))
        self.assertEqual(g_data["mcpServers"]["remote-docs"], {"httpUrl": "file:///tmp/mcp-docs"})
        self.assertNotIn("PYTHONPATH", g_data["mcpServers"]["manual_one"].get("env", {}))
        self.assertEqual(g_data["mcpServers"]["manual_one"]["env"]["FOO"], "1")

        # Claude preserves unmanaged existing server
        c_data = json.loads(claude_json.read_text(encoding="utf-8"))
        self.assertIn("existing", c_data["mcpServers"])

        # Codex TOML stays valid and preserves manual_one without duplicate table error
        t_data = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
        self.assertEqual(t_data["mcp_servers"]["manual_one"]["command"], "echo")
        self.assertEqual(t_data["mcp_servers"]["remote-docs"]["url"], "file:///tmp/mcp-docs")

        # Idempotent second run
        res2 = sync_mcp_all(self.root, dry_run=False)
        for c in res2["clients"]:
            self.assertEqual(c["action"], "unchanged")

    def test_level2_mcp_gateway_stdio_self_hosting(self) -> None:
        import sys
        from skillhub.mcp_sync import add_mcp_server

        repo_root = Path(__file__).resolve().parent.parent
        outer_root = Path(self._tmp.name) / "outer-skills"
        outer_root.mkdir(parents=True)

        add_mcp_server(
            outer_root,
            "inner-hub",
            command=sys.executable,
            args=["-m", "skillhub", "--root", str(self.root), "mcp"],
            cwd=str(repo_root),
        )

        gateway_srv = SkillHubMCPServer(skills_root=outer_root)
        try:
            # 1. list_mcp_servers does not connect yet (cached_tools == 0)
            list_resp = gateway_srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "list_mcp_servers", "arguments": {"agent": "claude"}},
                }
            )
            listed = json.loads(list_resp["result"]["content"][0]["text"])
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["servers"][0]["name"], "inner-hub")
            self.assertEqual(listed["servers"][0]["cached_tools"], 0)

            # 2. search_mcp_tools lazily connects, caches tools, and matches
            search_resp = gateway_srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "search_mcp_tools",
                        "arguments": {"query": "search_skills", "agent": "claude"},
                    },
                }
            )
            found = json.loads(search_resp["result"]["content"][0]["text"])
            self.assertGreaterEqual(found["count"], 1)
            self.assertEqual(found["results"][0]["server"], "inner-hub")
            self.assertEqual(found["results"][0]["tool"], "search_skills")

            # 3. call_mcp_tool forwards to upstream stdio MCP and logs mcp_call telemetry
            call_resp = gateway_srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "call_mcp_tool",
                        "arguments": {
                            "server": "inner-hub",
                            "tool": "search_skills",
                            "arguments": {"query": "剪辑字幕", "agent": "claude"},
                            "agent": "claude",
                        },
                    },
                }
            )
            self.assertFalse(call_resp["result"].get("isError", False))
            inner_payload = json.loads(call_resp["result"]["content"][0]["text"])
            self.assertEqual(inner_payload["results"][0]["name"], "ffmpeg-skill")

            stats = compute_stats(gateway_srv.conn, days=30, unused_days=30)
            self.assertEqual(stats["mcp_calls"], 1)
            self.assertEqual(stats["top_mcp_tools"][0]["name"], "mcp:inner-hub/search_skills")
        finally:
            gateway_srv.close()

    def test_level2_mcp_gateway_http_sse(self) -> None:
        from unittest.mock import patch
        from skillhub.mcp_sync import add_mcp_server

        seen_sessions: list[str | None] = []

        class _FakeHTTPResp:
            def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
                self.status = status
                self.headers = headers
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> _FakeHTTPResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        def fake_urlopen(req: object, timeout: float = 30.0) -> _FakeHTTPResp:
            body = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
            method = body.get("method")
            req_id = body.get("id")
            seen_sessions.append(req.get_header("Mcp-session-id"))  # type: ignore[attr-defined]

            if method == "notifications/initialized":
                return _FakeHTTPResp(202, {}, b"")
            if method == "initialize":
                resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}
                return _FakeHTTPResp(
                    200,
                    {"Content-Type": "application/json", "Mcp-Session-Id": "sess-42"},
                    json.dumps(resp).encode("utf-8"),
                )
            if method == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "query_wx_doc",
                                "description": "检索微信小程序与小游戏官方文档",
                                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                            }
                        ]
                    },
                }
                sse = f"event: message\ndata: {json.dumps(resp, ensure_ascii=False)}\n\n".encode("utf-8")
                return _FakeHTTPResp(200, {"Content-Type": "text/event-stream"}, sse)
            if method == "tools/call":
                q = (body.get("params") or {}).get("arguments", {}).get("q", "")
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"doc-hit:{q}"}], "isError": False},
                }
                sse = f"event: message\ndata: {json.dumps(resp, ensure_ascii=False)}\n\n".encode("utf-8")
                return _FakeHTTPResp(200, {"Content-Type": "text/event-stream"}, sse)
            raise AssertionError(f"Unexpected method: {method}")

        add_mcp_server(self.root, "mock-wx", url="file:///tmp/mock-wx-mcp")
        srv = SkillHubMCPServer(skills_root=self.root)
        try:
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                s_resp = srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 21,
                        "method": "tools/call",
                        "params": {"name": "search_mcp_tools", "arguments": {"query": "小程序文档", "agent": "codex"}},
                    }
                )
                s_data = json.loads(s_resp["result"]["content"][0]["text"])
                self.assertEqual(s_data["results"][0]["server"], "mock-wx")
                self.assertEqual(s_data["results"][0]["tool"], "query_wx_doc")

                c_resp = srv.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 22,
                        "method": "tools/call",
                        "params": {
                            "name": "call_mcp_tool",
                            "arguments": {"server": "mock-wx", "tool": "query_wx_doc", "arguments": {"q": "wx.login"}, "agent": "codex"},
                        },
                    }
                )
                self.assertEqual(c_resp["result"]["content"][0]["text"], "doc-hit:wx.login")
                self.assertIsNone(seen_sessions[0])
                self.assertIn("sess-42", seen_sessions[1:])
        finally:
            srv.close()

    def test_cli_smoke(self) -> None:
        proc = subprocess.run(
            ["python3", "-m", "skillhub", "--root", str(self.root), "scan"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("已索引技能数: 3", proc.stdout)


if __name__ == "__main__":
    unittest.main()
