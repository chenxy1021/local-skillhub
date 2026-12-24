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

    def test_tag_command_updates_manifest_and_search(self) -> None:
        from skillhub.doctor import update_skill_tags

        res = update_skill_tags(
            self.root,
            "impeccable",
            category="design",
            tags=["ui", "界面设计"],
            add_tags=["视觉打磨", "UI"],
        )
        self.assertEqual(res["category"], "design")
        self.assertEqual(res["tags"], ["ui", "界面设计", "视觉打磨"])

        res2 = update_skill_tags(self.root, "impeccable", remove_tags=["UI"])
        self.assertEqual(res2["tags"], ["界面设计", "视觉打磨"])

        # CLI tag subcommand updates manifest and reindexes immediately
        proc = subprocess.run(
            [
                "python3",
                "-m",
                "skillhub",
                "--root",
                str(self.root),
                "tag",
                "impeccable",
                "--add-tags",
                "前端审计",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("前端审计", data["tags"])

        conn = open_db(self.root)
        try:
            hits = search_skills(conn, "前端审计", limit=3)
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0]["name"], "impeccable")
        finally:
            conn.close()

        res3 = update_skill_tags(self.root, "impeccable", clear_tags=True)
        self.assertEqual(res3["tags"], [])

    def test_soft_disable_enable_glob_and_schema_migration(self) -> None:
        import sqlite3
        from skillhub.db import get_indexed_skill, list_indexed_skills
        from skillhub.doctor import set_skills_enabled

        # 1. Simulate legacy DB without `enabled` column and verify auto-migration
        db_path = self.root / ".skillhub.db"
        raw_conn = sqlite3.connect(str(db_path))
        try:
            raw_conn.execute(
                """
                CREATE TABLE skills (
                    name TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    skill_md_path TEXT NOT NULL,
                    description TEXT NOT NULL,
                    body TEXT NOT NULL,
                    version TEXT DEFAULT '',
                    tier TEXT DEFAULT 'on_demand',
                    category TEXT DEFAULT 'general',
                    tags TEXT DEFAULT '[]',
                    agents TEXT DEFAULT '["all"]',
                    source_type TEXT DEFAULT 'local',
                    status TEXT DEFAULT 'ok',
                    content_hash TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                )
                """
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        conn = open_db(self.root)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(skills)").fetchall()}
            self.assertIn("enabled", cols)
        finally:
            conn.close()

        # 2. Disable via glob pattern
        res_dis = set_skills_enabled(self.root, ["taptap-*", "nonexistent-*"], enabled=False)
        self.assertEqual(res_dis["matched"], ["taptap-app-edit"])
        self.assertEqual(res_dis["unmatched_patterns"], ["nonexistent-*"])

        manifest = load_manifest(self.root)
        records = scan_all_skills(self.root, manifest)
        conn = open_db(self.root)
        try:
            rebuild_index(conn, records)

            # Hidden from default list & search
            active_names = [s["name"] for s in list_indexed_skills(conn)]
            self.assertNotIn("taptap-app-edit", active_names)
            hits = search_skills(conn, "TapTap 发版 提审", limit=5)
            self.assertNotIn("taptap-app-edit", [h["name"] for h in hits])

            # Visible with include_disabled=True
            all_names = [s["name"] for s in list_indexed_skills(conn, include_disabled=True)]
            self.assertIn("taptap-app-edit", all_names)
            hits_all = search_skills(conn, "TapTap 发版 提审", limit=5, include_disabled=True)
            self.assertEqual(hits_all[0]["name"], "taptap-app-edit")
            self.assertFalse(hits_all[0]["enabled"])

            # Direct exact lookup still succeeds so explicit load_skill works
            direct = get_indexed_skill(conn, "taptap-app-edit")
            self.assertIsNotNone(direct)
            self.assertFalse(direct["enabled"])
        finally:
            conn.close()

        # 3. Re-enable and verify restored
        res_en = set_skills_enabled(self.root, ["taptap-app-edit"], enabled=True)
        self.assertEqual(res_en["matched"], ["taptap-app-edit"])
        manifest2 = load_manifest(self.root)
        records2 = scan_all_skills(self.root, manifest2)
        conn2 = open_db(self.root)
        try:
            rebuild_index(conn2, records2)
            hits2 = search_skills(conn2, "TapTap 发版 提审", limit=5)
            self.assertEqual(hits2[0]["name"], "taptap-app-edit")
        finally:
            conn2.close()

    def test_adaptive_telemetry_ranking(self) -> None:
        from skillhub.db import log_telemetry

        self._make_skill(
            "alpha-tool",
            '---\nname: alpha-tool\ndescription: "Generic workflow helper for deployment pipeline"\n---\n# Alpha\nDeployment helper.\n',
        )
        self._make_skill(
            "beta-tool",
            '---\nname: beta-tool\ndescription: "Generic workflow helper for deployment pipeline"\n---\n# Beta\nDeployment helper.\n',
        )

        manifest = load_manifest(self.root)
        records = scan_all_skills(self.root, manifest)
        conn = open_db(self.root)
        try:
            rebuild_index(conn, records)

            # beta-tool loaded 3 times; alpha-tool recalled 8 times with 0 loads
            for _ in range(3):
                log_telemetry(conn, event_type="load", agent="claude", skill_name="beta-tool")
            for _ in range(8):
                log_telemetry(conn, event_type="search", agent="claude", query="deployment", candidates=["alpha-tool"])

            hits_adaptive = search_skills(conn, "deployment pipeline", limit=5, use_telemetry=True)
            scores_adaptive = {h["name"]: h["score"] for h in hits_adaptive}
            self.assertEqual(hits_adaptive[0]["name"], "beta-tool")
            self.assertGreater(scores_adaptive["beta-tool"], scores_adaptive["alpha-tool"])

            hits_plain = search_skills(conn, "deployment pipeline", limit=5, use_telemetry=False)
            scores_plain = {h["name"]: h["score"] for h in hits_plain}
            self.assertAlmostEqual(scores_plain["beta-tool"], scores_plain["alpha-tool"], places=4)
        finally:
            conn.close()

    def test_doctor_diagnostics_and_cli(self) -> None:
        from skillhub.db import log_telemetry
        from skillhub.doctor import run_doctor, set_skills_enabled, update_skill_tags
        from skillhub.mcp_sync import add_mcp_server

        # Give impeccable English-only tags, disable taptap-app-edit, leave ffmpeg-skill untagged
        update_skill_tags(self.root, "impeccable", category="design", tags=["ui", "css"])
        set_skills_enabled(self.root, ["taptap-app-edit"], enabled=False)
        add_mcp_server(self.root, "uncached-mcp", command="echo", args=["hi"])

        # Broken symlink
        (self.root / "broken-link").symlink_to(self.root / "does-not-exist")

        manifest = load_manifest(self.root)
        records = scan_all_skills(self.root, manifest)
        conn = open_db(self.root)
        try:
            rebuild_index(conn, records)
            for _ in range(4):
                log_telemetry(conn, event_type="search", agent="claude", query="video", candidates=["ffmpeg-skill"])
        finally:
            conn.close()

        report = run_doctor(self.root, days=30, recall_threshold=3, check_mcp=False)
        self.assertEqual(report["disabled_skills"], ["taptap-app-edit"])
        self.assertIn("ffmpeg-skill", report["missing_tags"])
        self.assertIn("impeccable", report["missing_cjk_tags"])
        self.assertTrue(any(i["name"] == "broken-link" and i["status"] == "broken_symlink" for i in report["status_issues"]))
        self.assertTrue(any(n["name"] == "ffmpeg-skill" and n["recalled"] == 4 for n in report["noisy_skills"]))
        self.assertTrue(any(m["name"] == "uncached-mcp" and m["needs_refresh"] for m in report["mcp_servers"]))

        proc = subprocess.run(
            ["python3", "-m", "skillhub", "--root", str(self.root), "doctor", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cli_report = json.loads(proc.stdout)
        self.assertEqual(cli_report["disabled_skills"], ["taptap-app-edit"])

    def test_git_install_update_and_rollback_e2e(self) -> None:
        from skillhub.lifecycle import check_updates, rollback_skill, update_skills

        bare_repo = Path(self._tmp.name) / "remote-skill.git"
        work_repo = Path(self._tmp.name) / "work-skill"
        subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare_repo), str(work_repo)], check=True, capture_output=True)
        git_env = {
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@local",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@local",
        }
        (work_repo / "SKILL.md").write_text(
            "---\nname: git-demo\nversion: 1.0.0\ndescription: v1 skill\n---\n# Demo\nVersion 1 body.\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(work_repo), "add", "SKILL.md"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(work_repo), "commit", "-m", "v1"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(work_repo), "push", "origin", "HEAD"], check=True, capture_output=True, env=git_env)
        v1_sha = subprocess.check_output(["git", "-C", str(work_repo), "rev-parse", "HEAD"], text=True).strip()

        # 1. Install from local bare git repo via file:// URL
        entry = install_skill(self.root, bare_repo.as_uri(), name="git-demo")
        self.assertEqual(entry["source_type"], "git")
        self.assertEqual(entry["commit"], v1_sha)
        self.assertIn("Version 1 body.", (self.root / "git-demo" / "SKILL.md").read_text(encoding="utf-8"))

        # 2. Push v2 to bare repo and verify check_updates detects it
        (work_repo / "SKILL.md").write_text(
            "---\nname: git-demo\nversion: 2.0.0\ndescription: v2 skill\n---\n# Demo\nVersion 2 body.\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(work_repo), "add", "SKILL.md"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(work_repo), "commit", "-m", "v2"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(work_repo), "push", "origin", "HEAD"], check=True, capture_output=True, env=git_env)
        v2_sha = subprocess.check_output(["git", "-C", str(work_repo), "rev-parse", "HEAD"], text=True).strip()

        chk = check_updates(self.root, name="git-demo")
        self.assertEqual(len(chk), 1)
        self.assertEqual(chk[0]["status"], "update_available")

        # 3. Update to v2
        upd = update_skills(self.root, name="git-demo")
        self.assertTrue(upd[0]["changed"])
        self.assertEqual(upd[0]["new_commit"], v2_sha[:10])
        self.assertIn("Version 2 body.", (self.root / "git-demo" / "SKILL.md").read_text(encoding="utf-8"))

        # 4. Rollback to v1
        rb = rollback_skill(self.root, "git-demo")
        self.assertEqual(rb["rolled_back_to"], v1_sha[:10])
        self.assertIn("Version 1 body.", (self.root / "git-demo" / "SKILL.md").read_text(encoding="utf-8"))

    def test_stdio_mcp_env_isolation_and_pass_env(self) -> None:
        from skillhub.mcp_gateway import _build_subprocess_env

        fake_host = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/fakehome",
            "LC_ALL": "en_US.UTF-8",
            "XDG_CONFIG_HOME": "/tmp/xdg",
            "SUPER_SECRET_API_KEY": "sk-do-not-leak",
            "ALLOWED_TOKEN": "tok-123",
            "LEGACY_TOKEN": "tok-456",
        }

        # Default: safe whitelist only, secrets stripped
        env_default = _build_subprocess_env({}, base_env=fake_host)
        self.assertEqual(env_default["PATH"], "/usr/bin:/bin")
        self.assertEqual(env_default["LC_ALL"], "en_US.UTF-8")
        self.assertEqual(env_default["XDG_CONFIG_HOME"], "/tmp/xdg")
        self.assertNotIn("SUPER_SECRET_API_KEY", env_default)
        self.assertNotIn("ALLOWED_TOKEN", env_default)

        # Explicit env_vars / pass_env + static env overlay
        env_scoped = _build_subprocess_env(
            {"env_vars": ["ALLOWED_TOKEN"], "pass_env": ["LEGACY_TOKEN"], "env": {"CUSTOM": "val"}},
            base_env=fake_host,
        )
        self.assertEqual(env_scoped["ALLOWED_TOKEN"], "tok-123")
        self.assertEqual(env_scoped["LEGACY_TOKEN"], "tok-456")
        self.assertEqual(env_scoped["CUSTOM"], "val")
        self.assertNotIn("SUPER_SECRET_API_KEY", env_scoped)

        # Explicit opt-in inherit_env
        env_full = _build_subprocess_env({"inherit_env": True}, base_env=fake_host)
        self.assertEqual(env_full["SUPER_SECRET_API_KEY"], "sk-do-not-leak")

    def test_stdio_mcp_timeout_and_process_reap(self) -> None:
        import sys
        from skillhub.mcp_gateway import StdioMCPClient

        # 1. Hung process triggers TimeoutError and gets reaped cleanly
        hung = StdioMCPClient(
            "hung-srv",
            {
                "command": sys.executable,
                "args": ["-c", "import time; time.sleep(30)"],
                "startup_timeout": 0.3,
            },
        )
        try:
            with self.assertRaises(TimeoutError):
                hung.list_tools(timeout=0.3)
            self.assertIsNone(hung.proc)
        finally:
            hung.close()

        # 2. Immediate crash raises RuntimeError and cleans up
        crash = StdioMCPClient(
            "crash-srv",
            {
                "command": sys.executable,
                "args": ["-c", "import sys; sys.exit(1)"],
                "startup_timeout": 2.0,
            },
        )
        try:
            with self.assertRaises(RuntimeError):
                crash.list_tools(timeout=2.0)
            self.assertIsNone(crash.proc)
        finally:
            crash.close()

    def test_sync_edge_cases_and_corrupted_markers(self) -> None:
        missing_file = Path(self._tmp.name) / "nested" / "MISSING.md"
        empty_file = Path(self._tmp.name) / "EMPTY.md"
        empty_file.write_text("", encoding="utf-8")
        broken_marker_file = Path(self._tmp.name) / "BROKEN.md"
        broken_marker_file.write_text(f"# Custom\n\n{BEGIN_MARKER}\norphan line\n", encoding="utf-8")

        manifest = load_manifest(self.root)
        manifest["agents"] = [
            {"name": "a0", "instruction_file": str(missing_file), "skills_dir": None, "sync_pinned_symlinks": False},
            {"name": "a1", "instruction_file": str(empty_file), "skills_dir": None, "sync_pinned_symlinks": False},
            {"name": "a2", "instruction_file": str(broken_marker_file), "skills_dir": None, "sync_pinned_symlinks": False},
        ]
        records = scan_all_skills(self.root, manifest)

        res1 = sync_all(self.root, manifest, records, dry_run=False)
        self.assertEqual([x["action"] for x in res1["instructions"]], ["skipped_missing", "updated", "updated"])
        self.assertFalse(missing_file.exists())
        self.assertIn(BEGIN_MARKER, empty_file.read_text(encoding="utf-8"))
        self.assertIn(END_MARKER, broken_marker_file.read_text(encoding="utf-8"))

        # Second sync must be strictly idempotent
        res2 = sync_all(self.root, manifest, records, dry_run=False)
        self.assertEqual([x["action"] for x in res2["instructions"]], ["skipped_missing", "unchanged", "unchanged"])

    def test_scan_dry_run_and_doctor_fix(self) -> None:
        from skillhub.doctor import preview_scan_diff, run_doctor

        # Initial index of 3 skills
        manifest = load_manifest(self.root)
        conn = open_db(self.root)
        try:
            rebuild_index(conn, scan_all_skills(self.root, manifest))
        finally:
            conn.close()

        # Add a new skill, modify one, and add a broken symlink on disk without reindexing
        self._make_skill("new-skill", "---\nname: new-skill\ndescription: brand new\n---\nBody\n")
        (self.root / "impeccable" / "SKILL.md").write_text(
            "---\nname: impeccable\ndescription: Updated UI polish\n---\nNew body\n",
            encoding="utf-8",
        )
        broken = self.root / "stale-link"
        broken.symlink_to(self.root / "missing-target")

        # scan --dry-run reports diff without modifying DB
        diff = preview_scan_diff(self.root)
        self.assertTrue(diff["has_changes"])
        self.assertIn("new-skill", diff["added"])
        self.assertIn("stale-link", diff["added"])
        self.assertTrue(any(m["name"] == "impeccable" for m in diff["modified"]))

        # Verify DB was NOT modified by dry-run
        conn2 = open_db(self.root)
        try:
            self.assertEqual(conn2.execute("SELECT COUNT(*) FROM skills").fetchone()[0], 3)
        finally:
            conn2.close()

        # doctor --fix safely rebuilds stale index without deleting broken symlink
        rep = run_doctor(self.root, fix=True)
        self.assertFalse(rep["index_stale"])
        self.assertTrue(any("rebuilt_stale_index" in a for a in rep["fix_actions"]))
        self.assertTrue(broken.is_symlink())
        self.assertTrue(any("stale-link" in cmd for cmd in rep["manual_actions_required"]))

    def test_project_context_applicability_and_bilingual_bridge(self) -> None:
        from skillhub.context import detect_project_context

        # Create realistic skills with different platform/domain scopes
        self._make_skill(
            "systematic-debugging",
            '---\nname: systematic-debugging\ndescription: "Use when encountering any bug, error, or test failure"\n---\n# Debug\nSystematic root-cause debugging.\n',
        )
        self._make_skill(
            "test-driven-development",
            '---\nname: test-driven-development\ndescription: "Write unit tests before implementation code"\n---\n# TDD\nUnit testing discipline.\n',
        )
        self._make_skill(
            "taptap-development",
            '---\nname: taptap-development\ndescription: "TapTap 游戏开发辅助：性能优化、排查报错、单元测试与提审构建"\n---\n# TapTap\nPlatform SDK.\n',
        )
        self._make_skill(
            "vercel-react-best-practices",
            '---\nname: vercel-react-best-practices\ndescription: "React and Next.js refactoring and UI performance patterns"\n---\n# React\nFrontend patterns.\n',
        )
        self._make_skill(
            "godot-shader",
            '---\nname: godot-shader\ndescription: "Godot 4 shader and rendering guide"\n---\n# Godot\nShaders.\n',
        )
        self._make_skill(
            "tune-enemy-ai",
            '---\nname: tune-enemy-ai\ncategory: game-development\ndescription: "Build, debug, and balance combat enemy AI for action games"\n---\n# Enemy AI\nCombat AI.\n',
        )

        # Create 3 distinct synthetic project directories
        py_proj = Path(self._tmp.name) / "py-cli"
        py_proj.mkdir()
        (py_proj / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

        electron_proj = Path(self._tmp.name) / "electron-app"
        electron_proj.mkdir()
        (electron_proj / "package.json").write_text(
            json.dumps({"dependencies": {"electron": "^30.0.0", "react": "^18.0.0"}}),
            encoding="utf-8",
        )

        godot_proj = Path(self._tmp.name) / "godot-game"
        godot_proj.mkdir()
        (godot_proj / "project.godot").write_text("[application]\n", encoding="utf-8")

        self.assertIn("python", detect_project_context(py_proj).scopes)
        self.assertIn("electron", detect_project_context(electron_proj).scopes)
        self.assertIn("web-frontend", detect_project_context(electron_proj).scopes)
        self.assertIn("godot", detect_project_context(godot_proj).scopes)
        self.assertIn("game", detect_project_context(godot_proj).scopes)

        manifest = load_manifest(self.root)
        records = scan_all_skills(self.root, manifest)
        conn = open_db(self.root)
        try:
            rebuild_index(conn, records)

            # 1. Inside Python project: bilingual bridge recalls English-only universal skills,
            #    while out-of-scope taptap/react/godot skills are excluded!
            dbg_hits = search_skills(conn, "排查报错", limit=5, cwd=py_proj)
            self.assertEqual(dbg_hits[0]["name"], "systematic-debugging")
            self.assertNotIn("taptap-development", [h["name"] for h in dbg_hits])

            tdd_hits = search_skills(conn, "写单元测试", limit=5, cwd=py_proj)
            self.assertEqual(tdd_hits[0]["name"], "test-driven-development")
            self.assertNotIn("taptap-development", [h["name"] for h in tdd_hits])

            ref_hits = search_skills(conn, "重构代码", limit=5, cwd=py_proj)
            self.assertNotIn("vercel-react-best-practices", [h["name"] for h in ref_hits])

            # 2. Explicit query override: mentioning TapTap activates taptap scope even inside Python project
            tap_hits = search_skills(conn, "TapTap 提审", limit=5, cwd=py_proj)
            self.assertIn("taptap-development", [h["name"] for h in tap_hits])

            # 3. Inside Electron/React project: frontend React skill applies; Godot/TapTap excluded
            fe_hits = search_skills(conn, "refactor UI", limit=5, cwd=electron_proj)
            self.assertIn("vercel-react-best-practices", [h["name"] for h in fe_hits])
            self.assertNotIn("godot-shader", [h["name"] for h in fe_hits])

            # 4. Inside Godot game project: enemy AI + Godot shader apply; TapTap excluded
            ai_hits = search_skills(conn, "敌人AI调优", limit=5, cwd=godot_proj)
            self.assertEqual(ai_hits[0]["name"], "tune-enemy-ai")
            sh_hits = search_skills(conn, "shader", limit=5, cwd=godot_proj)
            self.assertEqual(sh_hits[0]["name"], "godot-shader")
            self.assertNotIn("taptap-development", [h["name"] for h in ai_hits])
        finally:
            conn.close()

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
