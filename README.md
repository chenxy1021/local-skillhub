# local-skillhub

English | [简体中文](./README.zh-CN.md)

> A local skill hub for multi-agent coding workflows: single source of truth (SSOT), bilingual hybrid-search MCP router, zero-friction usage telemetry, and automated multi-agent instruction sync.

`Python 3.10+` · `Zero Dependencies (stdlib only)` · `MCP JSON-RPC 2.0 (stdio)` · `SQLite FTS5` · `License: MITNC-1.0`

If you run multiple local AI coding agents side by side (**Claude Code, Codex, Gemini CLI, OpenCode, Pi**, etc.), skill sprawl hits fast: every agent maintains its own skill directory, loading rules, and global instruction file. Skills get duplicated, forgotten, never updated, and bloat system prompts.

`local-skillhub` solves this with **pure Python standard library code (zero third-party dependencies)**: it consolidates `~/.agents/skills` as your single source of truth, exposes a fast local stdio MCP server for on-demand skill discovery and loading, and automatically logs usage telemetry.

## Problems Solved

| Pain Point | How `local-skillhub` Solves It |
| :--- | :--- |
| Skills scattered across 5–6 agent directories with duplicates | Consolidates `~/.agents/skills` as SSOT; registers project-local skills in place via `external_skills` |
| Dozens of `SKILL.md` files bloating agent context | **Progressive disclosure**: `search_skills` returns concise summaries; `load_skill` fetches full `SKILL.md` only when needed |
| Static quick-reference tables miss long-tail skills | Replaces manual lookup tables with hybrid SQLite FTS5 + CJK bigram & token-coverage search |
| No visibility into which installed skills are actually used | Automatic local telemetry (`telemetry_events`) + `skillhub stats` to spot top skills and unused dead skills |
| Upstream skill updates go unnoticed | `skillhub.json` lock entries track Git sources and commits with `check` / `update` / `rollback` |
| Updating 6 global instruction files by hand on every change | `skillhub sync` manages only `<!-- skillhub:begin/end -->` blocks without touching custom rules (`--dry-run` supported) |

## Architecture

```text
~/.agents/skills/                   # Single Source of Truth (SSOT)
├── <skill-name>/SKILL.md           # Local or Git-managed skills
├── skillhub.json                   # Manifest, tiers (pinned/routed), external_skills & Git lock
└── .skillhub/
    └── skillhub.db                 # SQLite: skill index + FTS5 + telemetry_events

Control Plane (skillhub CLI)
├── init / scan / list / search     # Initialize, index, and test hybrid search locally
├── sync [--dry-run]                # Marker-block sync for agent instruction files & optional SKILLS.md
├── install / remove                # Install/remove skills from Git URLs or local paths
├── check / update / rollback       # Check upstream commits, update, and roll back
└── stats                           # Usage counts, recalled-but-never-loaded ratio, unused skills

Data Plane (skillhub mcp — stdio MCP Server)
├── search_skills(query, agent)     # Hybrid English/CJK search returning Top-K summaries
├── load_skill(name, agent)         # Returns full SKILL.md + companion files and logs telemetry
├── list_skills(agent, category)    # Browse indexed skills
└── skill_stats(days)               # Query usage statistics
```

See [`DESIGN.md`](./DESIGN.md) for architecture details.

## Quick Start

### 1. Clone

Requires **Python 3.10+** with zero external packages:

```bash
git clone <your-repo-url> local-skillhub
cd local-skillhub

# Optional: editable install for global `skillhub` CLI
pip install -e .
```

> You can also run directly via `python3 -m skillhub` without installing.

### 2. Initialize & Index

Uses `~/.agents/skills` as SSOT by default (override with `--root` or `SKILLHUB_ROOT`):

```bash
python3 -m skillhub init
python3 -m skillhub list
```

### 3. Test Hybrid Search

```bash
python3 -m skillhub search "frontend UI polish"
python3 -m skillhub search "剪视频 字幕"
```

### 4. Sync Agent Global Instructions

Preview first, then apply:

```bash
python3 -m skillhub sync --dry-run
python3 -m skillhub sync
```

`sync` only updates content between `<!-- skillhub:begin -->` and `<!-- skillhub:end -->`, leaving your personal rules intact. Default targets (customizable in `skillhub.json`):

- `~/.claude/CLAUDE.md`
- `~/.codex/AGENTS.md`
- `~/.pi/agent/AGENTS.md`
- `~/.config/opencode/AGENTS.md`
- `~/.gemini/GEMINI.md`
- `~/.gemini/config/rules/skill-routing.md`

## Connecting MCP Clients

Replace `/path/to/local-skillhub` and `/path/to/.agents/skills` with your local paths.

### Claude Code / OpenCode / Pi (JSON)

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "python3",
      "args": ["-m", "skillhub", "mcp"],
      "cwd": "/path/to/local-skillhub",
      "env": {
        "PYTHONPATH": "/path/to/local-skillhub",
        "SKILLHUB_ROOT": "/Users/<your-user>/.agents/skills"
      }
    }
  }
}
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.skillhub]
command = "python3"
args = ["-m", "skillhub", "mcp"]
cwd = "/path/to/local-skillhub"

[mcp_servers.skillhub.env]
PYTHONPATH = "/path/to/local-skillhub"
SKILLHUB_ROOT = "/Users/<your-user>/.agents/skills"
```

### Gemini CLI (`~/.gemini/settings.json`)

> Gemini CLI blocks `PYTHONPATH` for security. Set `cwd` to the repository root so `python3 -m skillhub mcp` starts cleanly from any working directory.

```json
{
  "mcpServers": {
    "skillhub": {
      "command": "python3",
      "args": ["-m", "skillhub", "mcp"],
      "cwd": "/path/to/local-skillhub",
      "env": {
        "SKILLHUB_ROOT": "/Users/<your-user>/.agents/skills"
      }
    }
  }
}
```

## CLI Reference

| Command | Description |
| :--- | :--- |
| `skillhub init [--force]` | Create `skillhub.json` in the SSOT directory and build the initial index |
| `skillhub scan [--json]` | Scan SSOT skills and `external_skills`, rebuilding the SQLite FTS5 index |
| `skillhub list [--tier pinned\|routed] [--agent <name>]` | List indexed skills, tiers, and health status |
| `skillhub search <query> [--limit 5]` | Run hybrid English/CJK search (same ranker used by MCP) |
| `skillhub show <name>` | Inspect skill metadata and full `SKILL.md` |
| `skillhub sync [--dry-run] [--write-skills-md]` | Sync routing blocks into agent instruction files (optionally regenerate read-only `SKILLS.md`) |
| `skillhub install <git-url\|local-path> [--subdir <dir>] [--name <name>] [--force]` | Install a skill into SSOT, record Git lock metadata, and re-index |
| `skillhub remove <name>` | Remove a managed skill or unregister an external skill and re-index |
| `skillhub check [name]` | Check upstream Git commits via `git ls-remote` (read-only) |
| `skillhub update [name]` | Pull latest upstream commit, save `previous_commit`, and re-index |
| `skillhub rollback <name>` | Revert a Git-managed skill to its recorded `previous_commit` |
| `skillhub stats [--days 30] [--unused-days 30]` | Show search/load totals, top skills, recalled-never-loaded skills, and unused skills |
| `skillhub mcp` | Start the stdio JSON-RPC 2.0 MCP server |

## Configuration (`skillhub.json`)

`~/.agents/skills/skillhub.json` holds your manifest, skill tiers, external registrations, and Git lock entries:

- **`skills`**: Add `tier` (`routed` or `pinned`), `category`, bilingual `tags` (helpful for matching Chinese queries against English-only `SKILL.md` descriptions), and Git upstream fields (`source_type`, `source_url`, `subdir`, `ref`, `commit`).
- **`external_skills`**: Register project-local or runtime-bundled skills in place without moving them into `~/.agents/skills`.
- **`agents`**: Configure target instruction files; set `sync_pinned_symlinks: true` to automatically symlink `pinned` skills into an agent's native skills directory.

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests cover YAML frontmatter parsing, hybrid English/CJK search and FTS5 query sanitization, idempotent marker-block syncing, install/remove lifecycle, and end-to-end MCP JSON-RPC 2.0 + telemetry.

## Scope & Non-Goals

- **Standard-compatible**: Reads standard `SKILL.md` + YAML frontmatter without inventing a proprietary format.
- **Non-invasive**: Integrates solely via standard MCP and instruction-file marker blocks.
- **Simple multi-machine sync**: Track `skillhub.json` and your local skills in a private Git repo, then run `git pull && skillhub sync` on a new machine.
- **Non-goals**: No web dashboard or cloud hosting; optional local embedding reranking can be plugged into `search.py` when your catalog grows past 100+ skills.

## License

Licensed under the **MIT + NO CLAUDE License (`MITNC-1.0`, `LicenseRef-MITNC-1.0`)**. See [`LICENSE`](./LICENSE) for full terms.
