# local-skillhub

English | [简体中文](./README.zh-CN.md)

> A local skill hub & MCP aggregator gateway for multi-agent coding workflows: single source of truth (`~/.agents/skills`), bilingual hybrid-search MCP router, local usage telemetry, and marker-block multi-agent instruction sync.

`Python 3.10+` · `Zero Dependencies (stdlib only)` · `MCP JSON-RPC 2.0 (stdio)` · `SQLite FTS5` · `License: MITNC-1.0`

## Architecture (One-Liner)

`~/.agents/skills` acts as your single source of truth (`skillhub.json` + SQLite FTS5 index & telemetry); the `skillhub` CLI handles indexing, Git lifecycle, diagnostics, and marker-block sync, while `skillhub mcp` serves progressive-disclosure skill routing and a lazy-loading Level 2 MCP gateway over stdio. See [`DESIGN.md`](./DESIGN.md) for full architecture details and [`CHANGELOG.md`](./CHANGELOG.md) for release notes.

## Install & Quick Start

Requires **Python 3.10+** with zero third-party packages:

```bash
git clone <your-repo-url> local-skillhub
cd local-skillhub

# Recommended: global CLI via uv or pipx (editable)
uv tool install -e .
# or: pipx install -e .
# or: pip install -e .
```

> You can also run directly via `python3 -m skillhub` without installing.

### 1. Initialize, Preview & Index

```bash
skillhub init
skillhub scan --dry-run
skillhub list
```

### 2. Search & Health Check

```bash
skillhub search "frontend UI polish"
skillhub search "剪视频 字幕"
skillhub doctor
skillhub doctor --fix
```

### 3. Sync Agent Global Instructions

Preview first, then apply (updates only `<!-- skillhub:begin/end -->` blocks; skips missing files):

```bash
skillhub sync --dry-run
skillhub sync
```

## Connecting MCP Clients

Point your agent's MCP config to `skillhub mcp` (or `python3 -m skillhub mcp` with `cwd` set to this repo):

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "skillhub",
      "args": ["mcp"],
      "env": {
        "SKILLHUB_ROOT": "/Users/<your-user>/.agents/skills"
      }
    }
  }
}
```

> **Security**: Upstream stdio MCP child processes launched by the Level 2 gateway receive a minimal safe environment whitelist by default (`PATH`, `HOME`, `USER`, `LANG`, `LC_*`, `XDG_*`, `TMPDIR`, proxy/cert vars). Use `env_vars` / `pass_env` in `skillhub.json` to explicitly forward host secrets, `env` for static values, or `inherit_env: true` if full inheritance is required.

## CLI Reference

| Command | Description |
| :--- | :--- |
| `skillhub init [--force]` | Initialize `skillhub.json` and build the SQLite FTS5 index |
| `skillhub scan [--dry-run] [--json]` | Preview or rebuild the skill index from disk + `external_skills` |
| `skillhub list [--tier pinned\|routed] [--all]` | List indexed skills (`--all` / `--include-disabled` shows disabled) |
| `skillhub search <query> [--limit 5] [--include-disabled]` | Run hybrid English/CJK search |
| `skillhub show <name>` | Inspect skill metadata and full `SKILL.md` |
| `skillhub tag <name> [--category C] [--add-tags a,b]` | Update `category` / `tags` in `skillhub.json` and re-index |
| `skillhub disable\|enable <pattern...>` | Soft-disable or re-enable skills by exact name or glob pattern |
| `skillhub doctor [--fix] [--check-mcp] [--json]` | Audit symlinks, stale index, missing tags, noisy recalls, and MCP cache |
| `skillhub sync [--dry-run] [--write-skills-md]` | Sync routing blocks into agent instruction files |
| `skillhub install\|remove\|check\|update\|rollback` | Manage Git-locked or local skills |
| `skillhub mcp-add\|mcp-list\|mcp-remove\|mcp-refresh\|sync-mcp` | Manage upstream MCP servers and gateway cache |
| `skillhub stats [--days 30]` | Show search/load counts, top skills, and unused skills |
| `skillhub mcp` | Start the stdio JSON-RPC 2.0 MCP server & gateway |

## Development & Tests

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

## License

Licensed under **MIT + NO CLAUDE License (`MITNC-1.0`, `LicenseRef-MITNC-1.0`)**. See [`LICENSE`](./LICENSE).
