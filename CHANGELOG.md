# Changelog

All notable changes to `local-skillhub` are documented in this file.

## [Unreleased]

### Security
- **Stdio MCP environment isolation**: `StdioMCPClient` now spawns child processes with a minimal safe environment whitelist (`PATH`, `HOME`, `USER`, `LANG`, `LC_*`, `XDG_*`, `TMPDIR`, proxy/cert vars) instead of inheriting the full host `os.environ`. Use `env_vars` / `pass_env` to explicitly forward named host variables, `env` for static key-values, or `inherit_env: true` to opt into full inheritance.

### Added
- **`skillhub doctor [--fix] [--check-mcp]`**: Audits broken/unreadable symlinks, stale SQLite index, missing `tags`/CJK tags/`category`, high-recall zero-load noise, disabled skills, and upstream MCP gateway cache/live handshake status. `--fix` performs safe, non-destructive repairs (rebuilding stale index and optionally refreshing MCP catalogs) without deleting user files.
- **`skillhub scan --dry-run`**: Previews added, modified, and removed skills compared against `.skillhub.db` without writing to disk.
- **`skillhub tag`**: CLI subcommand to update `category` and `tags` (`--tags`, `--add-tags`, `--remove-tags`, `--clear-tags`) in `skillhub.json` and auto-reindex.
- **`skillhub disable` / `skillhub enable`**: Soft-disable or re-enable skills by exact name or glob pattern (`fnmatch`), hiding them from default `list` and `search` while preserving explicit `load_skill` access. Includes idempotent SQLite `ALTER TABLE` schema migration.
- **Adaptive telemetry ranking**: Gentle, bounded score adjustment in `search_skills` over a 90-day window (slight boost for loaded skills, slight damping for repeatedly recalled zero-load noise).
- **CI & Regression Suite**: Added GitHub Actions workflow (`.github/workflows/ci.yml`) across Python 3.10–3.13 (Ubuntu + macOS) and expanded regression tests covering local Git `install`/`update`/`rollback`, stdio MCP env isolation & timeout/process reaping, `sync` edge-case idempotency, `scan --dry-run`, and `doctor --fix`.

## [0.1.0]

### Added
- Single source of truth (`~/.agents/skills`) with `skillhub.json` manifest and SQLite FTS5 + CJK hybrid search.
- Level 1 (`sync-mcp`) and Level 2 lazy-loading MCP Aggregator Gateway (stdio + Streamable HTTP/SSE) with configurable timeouts and headers.
- Multi-agent instruction marker-block sync (`skillhub sync --dry-run`) and deduplicated parallel Git update checks (`check` / `update` / `rollback`).
- Local usage telemetry (`telemetry_events`) and `skillhub stats`.
