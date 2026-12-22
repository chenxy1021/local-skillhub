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
