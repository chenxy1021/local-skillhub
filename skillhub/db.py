"""SQLite index (FTS5 + CJK bigrams) and usage telemetry store for local-skillhub."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from skillhub.config import get_db_path, get_state_dir
from skillhub.context import infer_skill_scopes
from skillhub.parser import SkillRecord

CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
ALNUM_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


def tokenize_for_fts(text: str) -> str:
    """Convert mixed Chinese/English text into FTS5-friendly space-separated tokens.

    - Lowercase alphanumeric tokens (plus hyphen/underscore splits)
    - CJK unigrams and overlapping bigrams so Chinese substring queries match reliably
    """
    if not text:
        return ""
    lowered = text.lower()
    tokens: list[str] = []

    for tok in ALNUM_TOKEN_RE.findall(lowered):
        tokens.append(tok)
        if "-" in tok or "_" in tok or "." in tok:
            for part in re.split(r"[-_.]", tok):
                if part and part != tok:
                    tokens.append(part)

    for run in CJK_RUN_RE.findall(lowered):
        # Bigrams capture phrase semantics; unigrams capture single-char intents
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
            for ch in run:
                tokens.append(ch)

    return " ".join(tokens)


def open_db(skills_root: Path) -> sqlite3.Connection:
    """Open and initialize the SQLite database under <skills_root>/.skillhub/skillhub.db."""
    state_dir = get_state_dir(skills_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = get_db_path(skills_root)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS skills (
            name TEXT PRIMARY KEY,
            description TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL,
            skill_md_path TEXT NOT NULL,
            version TEXT NOT NULL DEFAULT '',
            tier TEXT NOT NULL DEFAULT 'routed',
            category TEXT NOT NULL DEFAULT 'general',
            tags_json TEXT NOT NULL DEFAULT '[]',
            agents_json TEXT NOT NULL DEFAULT '["all"]',
            source_type TEXT NOT NULL DEFAULT 'local',
            source_url TEXT NOT NULL DEFAULT '',
            commit_sha TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL DEFAULT '',
            body_preview TEXT NOT NULL DEFAULT '',
            is_symlink INTEGER NOT NULL DEFAULT 0,
            symlink_target TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ok',
            enabled INTEGER NOT NULL DEFAULT 1,
            scopes_json TEXT DEFAULT '[]',
            updated_at REAL NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(
            name,
            name_tokens,
            desc_tokens,
            tags_tokens,
            body_tokens,
            tokenize = 'unicode61'
        );

        CREATE TABLE IF NOT EXISTS telemetry_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            event_type TEXT NOT NULL,
            agent TEXT NOT NULL DEFAULT 'unknown',
            query TEXT NOT NULL DEFAULT '',
            skill_name TEXT NOT NULL DEFAULT '',
            candidates_json TEXT NOT NULL DEFAULT '[]',
            extra_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_telemetry_ts ON telemetry_events(ts);
        CREATE INDEX IF NOT EXISTS idx_telemetry_type_skill ON telemetry_events(event_type, skill_name);
        CREATE INDEX IF NOT EXISTS idx_telemetry_type_ts ON telemetry_events(event_type, ts);

        CREATE TABLE IF NOT EXISTS mcp_tools (
            server TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            input_schema_json TEXT NOT NULL DEFAULT '{}',
            updated_at REAL NOT NULL,
            PRIMARY KEY (server, tool_name)
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS mcp_tools_fts USING fts5(
            server,
            tool_name,
            name_tokens,
            desc_tokens,
            tokenize = 'unicode61'
        );
        """
    )
    existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(skills)").fetchall()}
    if "enabled" not in existing_cols:
        conn.execute("ALTER TABLE skills ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    if "scopes_json" not in existing_cols:
        conn.execute("ALTER TABLE skills ADD COLUMN scopes_json TEXT DEFAULT NULL")
    conn.commit()


def upsert_mcp_tools(conn: sqlite3.Connection, server: str, tools: list[dict[str, Any]]) -> int:
    """Replace cached tools for a single upstream MCP server."""
    now = time.time()
    inserted = 0
    with conn:
        conn.execute("DELETE FROM mcp_tools WHERE server = ?", (server,))
        conn.execute("DELETE FROM mcp_tools_fts WHERE server = ?", (server,))
        for t in tools:
            t_name = str(t.get("name") or "").strip()
            if not t_name:
                continue
            desc = str(t.get("description") or "").strip()
            schema = t.get("inputSchema") or {}
            conn.execute(
                """
                INSERT INTO mcp_tools (server, tool_name, description, input_schema_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (server, t_name, desc, json.dumps(schema, ensure_ascii=False), now),
            )
            conn.execute(
                """
                INSERT INTO mcp_tools_fts (server, tool_name, name_tokens, desc_tokens)
                VALUES (?, ?, ?, ?)
                """,
                (server, t_name, tokenize_for_fts(f"{server} {t_name}"), tokenize_for_fts(desc)),
            )
            inserted += 1
    return inserted


def count_cached_mcp_tools(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT server, COUNT(*) AS cnt FROM mcp_tools GROUP BY server").fetchall()
    return {r["server"]: int(r["cnt"]) for r in rows}


def search_mcp_tools_db(
    conn: sqlite3.Connection,
    query: str,
    allowed_servers: set[str],
    server_filter: str | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Hybrid search over cached upstream MCP tools."""
    limit = max(1, min(int(limit or 8), 30))
    if not allowed_servers:
        return []
    if server_filter:
        if server_filter not in allowed_servers:
            return []
        target_servers = {server_filter}
    else:
        target_servers = allowed_servers

    rows = conn.execute("SELECT * FROM mcp_tools ORDER BY lower(server), lower(tool_name)").fetchall()
    candidates = [
        {
            "server": r["server"],
            "tool": r["tool_name"],
            "description": r["description"],
            "inputSchema": json.loads(r["input_schema_json"] or "{}"),
        }
        for r in rows
        if r["server"] in target_servers
    ]
    if not candidates:
        return []

    query = (query or "").strip()
    if not query:
        return candidates[:limit]

    raw_tokens = tokenize_for_fts(query).split()
    terms: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        clean = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", tok.lower())
        if clean and clean not in seen:
            seen.add(clean)
            terms.append(clean)
    terms = terms[:32]

    fts_scores: dict[tuple[str, str], float] = {}
    if terms:
        expr = " OR ".join(f'"{t}"' for t in terms)
        try:
            f_rows = conn.execute(
                """
                SELECT server, tool_name, bm25(mcp_tools_fts, 0.0, 0.0, 5.0, 2.5) AS rank
                FROM mcp_tools_fts
                WHERE mcp_tools_fts MATCH ?
                ORDER BY rank ASC
                LIMIT 60
                """,
                (expr,),
            ).fetchall()
            raw_vals = [max(0.0, -float(r["rank"])) for r in f_rows]
            denom = max(raw_vals) if raw_vals and max(raw_vals) > 0 else 1.0
            for r, val in zip(f_rows, raw_vals):
                fts_scores[(r["server"], r["tool_name"])] = val / denom
        except sqlite3.OperationalError:
            fts_scores = {}

    q_lower = query.lower()
    meaningful = [t for t in terms if len(t) >= 2] or terms
    scored: list[tuple[float, dict[str, Any]]] = []
    for item in candidates:
        s_l = item["server"].lower()
        t_l = item["tool"].lower()
        d_l = item["description"].lower()
        combined = f"{s_l} {t_l} {d_l}"
        score = 0.0
        if q_lower == t_l or q_lower == f"{s_l}/{t_l}":
            score += 5.0
        elif t_l in q_lower or q_lower in t_l or q_lower in s_l:
            score += 2.2
        if len(q_lower) >= 2 and q_lower in d_l:
            score += 1.5
        score += 2.2 * fts_scores.get((item["server"], item["tool"]), 0.0)
        if meaningful:
            hits = sum(1 for t in meaningful if t in combined)
            score += 2.0 * (hits / len(meaningful))
        if score > 0.05:
            out = dict(item)
            out["score"] = round(score, 4)
            scored.append((out["score"], out))

    scored.sort(key=lambda x: (-x[0], x[1]["server"].lower(), x[1]["tool"].lower()))
    return [x[1] for x in scored[:limit]]


def rebuild_index(conn: sqlite3.Connection, records: list[SkillRecord]) -> int:
    """Replace the skills table and FTS5 index atomically with scanned records."""
    now = time.time()
    with conn:
        conn.execute("DELETE FROM skills;")
        conn.execute("DELETE FROM skills_fts;")
        for r in records:
            conn.execute(
                """
                INSERT INTO skills (
                    name, description, path, skill_md_path, version, tier, category,
                    tags_json, agents_json, source_type, source_url, commit_sha,
                    content_hash, body_preview, is_symlink, symlink_target, status, enabled, scopes_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.name,
                    r.description,
                    r.path,
                    r.skill_md_path,
                    r.version,
                    r.tier,
                    r.category,
                    json.dumps(r.tags, ensure_ascii=False),
                    json.dumps(r.agents, ensure_ascii=False),
                    r.source_type,
                    r.source_url,
                    r.commit,
                    r.content_hash,
                    r.body_preview,
                    1 if r.is_symlink else 0,
                    r.symlink_target,
                    r.status,
                    1 if r.enabled else 0,
                    json.dumps(r.scopes, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO skills_fts (name, name_tokens, desc_tokens, tags_tokens, body_tokens)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    r.name,
                    tokenize_for_fts(r.name),
                    tokenize_for_fts(r.description),
                    tokenize_for_fts(" ".join(r.tags) + " " + r.category),
                    tokenize_for_fts(r.body_preview),
                ),
            )
    return len(records)


def list_indexed_skills(
    conn: sqlite3.Connection,
    tier: str | None = None,
    agent: str | None = None,
    category: str | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM skills ORDER BY lower(name) ASC").fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        if not include_disabled and not item["enabled"]:
            continue
        if tier and item["tier"] != tier:
            continue
        if category and item["category"].lower() != category.lower():
            continue
        if agent and agent not in ("all", "unknown"):
            allowed = [a.lower() for a in item["agents"]]
            if "all" not in allowed and agent.lower() not in allowed:
                continue
        result.append(item)
    return result


def _agent_allows(agents_list: list[str], agent: str | None) -> bool:
    if not agent or agent in ("all", "unknown"):
        return True
    allowed = [a.lower() for a in agents_list]
    return "all" in allowed or agent.lower() in allowed


def fetch_search_candidates(
    conn: sqlite3.Connection,
    match_expr: str,
    q_lower: str,
    *,
    agent: str | None = None,
    include_disabled: bool = False,
    limit: int = 80,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Fetch only FTS5 + name/description substring matched candidates in SQL."""
    candidates_by_name: dict[str, dict[str, Any]] = {}
    fts_scores: dict[str, float] = {}
    enabled_clause = "" if include_disabled else "AND s.enabled = 1"

    if match_expr:
        try:
            rows = conn.execute(
                f"""
                SELECT s.*, bm25(skills_fts, 0.0, 6.0, 3.0, 2.0, 1.0) AS rank
                FROM skills_fts
                JOIN skills s ON s.name = skills_fts.name
                WHERE skills_fts MATCH ? {enabled_clause}
                ORDER BY rank ASC
                LIMIT ?
                """,
                (match_expr, limit),
            ).fetchall()
            if rows:
                raw_vals = [max(0.0, -float(r["rank"])) for r in rows]
                max_val = max(raw_vals) if raw_vals else 1.0
                denom = max_val if max_val > 0 else 1.0
                for r, val in zip(rows, raw_vals):
                    item = _row_to_dict(r)
                    if not _agent_allows(item["agents"], agent):
                        continue
                    candidates_by_name[item["name"]] = item
                    fts_scores[item["name"]] = val / denom
        except sqlite3.OperationalError:
            pass

    if q_lower and len(q_lower) >= 2:
        like_pat = f"%{q_lower}%"
        name_rows = conn.execute(
            f"""
            SELECT * FROM skills s
            WHERE lower(s.name) LIKE ? {enabled_clause}
            LIMIT 20
            """,
            (like_pat,),
        ).fetchall()
        for r in name_rows:
            name = r["name"]
            if name in candidates_by_name:
                continue
            item = _row_to_dict(r)
            if _agent_allows(item["agents"], agent):
                candidates_by_name[name] = item

    return list(candidates_by_name.values()), fts_scores


def get_telemetry_weights(conn: sqlite3.Connection, days: int = 90) -> dict[str, tuple[int, int]]:
    """Return {skill_name: (load_count, recall_count)} over the recent window."""
    since = time.time() - days * 86400
    loads: dict[str, int] = {}
    for r in conn.execute(
        """
        SELECT skill_name, COUNT(*) AS cnt
        FROM telemetry_events
        WHERE event_type = 'load' AND ts >= ? AND skill_name != ''
        GROUP BY skill_name
        """,
        (since,),
    ).fetchall():
        loads[r["skill_name"]] = int(r["cnt"])

    recalls: dict[str, int] = {}
    for r in conn.execute(
        "SELECT candidates_json FROM telemetry_events WHERE event_type = 'search' AND ts >= ?",
        (since,),
    ).fetchall():
        try:
            cands = json.loads(r["candidates_json"] or "[]")
        except json.JSONDecodeError:
            cands = []
        for c in cands:
            if isinstance(c, str) and c:
                recalls[c] = recalls.get(c, 0) + 1

    all_names = set(loads.keys()) | set(recalls.keys())
    return {name: (loads.get(name, 0), recalls.get(name, 0)) for name in all_names}


def get_indexed_skill(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM skills WHERE lower(name) = lower(?)", (name,)).fetchone()
    return _row_to_dict(row) if row else None


def log_telemetry(
    conn: sqlite3.Connection,
    event_type: str,
    agent: str = "unknown",
    query: str = "",
    skill_name: str = "",
    candidates: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO telemetry_events (ts, event_type, agent, query, skill_name, candidates_json, extra_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                event_type,
                agent or "unknown",
                query or "",
                skill_name or "",
                json.dumps(candidates or [], ensure_ascii=False),
                json.dumps(extra or {}, ensure_ascii=False),
            ),
        )


def compute_stats(
    conn: sqlite3.Connection,
    days: int = 30,
    unused_days: int = 30,
) -> dict[str, Any]:
    now = time.time()
    since = now - days * 86400
    unused_since = now - unused_days * 86400

    all_skills = [r["name"] for r in conn.execute("SELECT name FROM skills ORDER BY lower(name)").fetchall()]

    search_count = conn.execute(
        "SELECT COUNT(*) FROM telemetry_events WHERE event_type = 'search' AND ts >= ?",
        (since,),
    ).fetchone()[0]
    load_count = conn.execute(
        "SELECT COUNT(*) FROM telemetry_events WHERE event_type = 'load' AND ts >= ?",
        (since,),
    ).fetchone()[0]

    top_loaded_rows = conn.execute(
        """
        SELECT skill_name, COUNT(*) AS cnt, MAX(ts) AS last_ts
        FROM telemetry_events
        WHERE event_type = 'load' AND ts >= ? AND skill_name != ''
        GROUP BY skill_name
        ORDER BY cnt DESC, last_ts DESC
        LIMIT 20
        """,
        (since,),
    ).fetchall()
    top_loaded = [{"name": r["skill_name"], "loads": r["cnt"], "last_used": r["last_ts"]} for r in top_loaded_rows]

    by_agent_rows = conn.execute(
        """
        SELECT agent,
               SUM(CASE WHEN event_type = 'search' THEN 1 ELSE 0 END) AS searches,
               SUM(CASE WHEN event_type = 'load' THEN 1 ELSE 0 END) AS loads
        FROM telemetry_events
        WHERE ts >= ?
        GROUP BY agent
        ORDER BY loads DESC, searches DESC
        """,
        (since,),
    ).fetchall()
    by_agent = [
        {"agent": r["agent"], "searches": r["searches"], "loads": r["loads"]}
        for r in by_agent_rows
    ]

    # Count how often each skill appeared in search candidates vs got loaded
    recalled_counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT candidates_json FROM telemetry_events WHERE event_type = 'search' AND ts >= ?",
        (since,),
    ).fetchall():
        try:
            cands = json.loads(row["candidates_json"])
        except json.JSONDecodeError:
            cands = []
        for c in cands:
            recalled_counts[c] = recalled_counts.get(c, 0) + 1

    loaded_counts: dict[str, int] = {r["name"]: r["loads"] for r in top_loaded}
    for row in conn.execute(
        """
        SELECT skill_name, COUNT(*) AS cnt
        FROM telemetry_events
        WHERE event_type = 'load' AND ts >= ? AND skill_name != ''
        GROUP BY skill_name
        """,
        (since,),
    ).fetchall():
        loaded_counts[row["skill_name"]] = row["cnt"]

    recalled_never_loaded = [
        {"name": name, "recalled": cnt, "loads": loaded_counts.get(name, 0)}
        for name, cnt in sorted(recalled_counts.items(), key=lambda kv: kv[1], reverse=True)
        if cnt >= 2 and loaded_counts.get(name, 0) == 0
    ]

    recently_loaded = {
        r["skill_name"]
        for r in conn.execute(
            "SELECT DISTINCT skill_name FROM telemetry_events WHERE event_type = 'load' AND ts >= ?",
            (unused_since,),
        ).fetchall()
    }
    unused_skills = [name for name in all_skills if name not in recently_loaded]

    mcp_call_count = conn.execute(
        "SELECT COUNT(*) FROM telemetry_events WHERE event_type = 'mcp_call' AND ts >= ?",
        (since,),
    ).fetchone()[0]
    top_mcp_rows = conn.execute(
        """
        SELECT skill_name, COUNT(*) AS cnt, MAX(ts) AS last_ts
        FROM telemetry_events
        WHERE event_type = 'mcp_call' AND ts >= ? AND skill_name != ''
        GROUP BY skill_name
        ORDER BY cnt DESC, last_ts DESC
        LIMIT 20
        """,
        (since,),
    ).fetchall()
    top_mcp_tools = [{"name": r["skill_name"], "calls": r["cnt"], "last_used": r["last_ts"]} for r in top_mcp_rows]

    return {
        "window_days": days,
        "unused_window_days": unused_days,
        "total_indexed_skills": len(all_skills),
        "searches": search_count,
        "loads": load_count,
        "mcp_calls": mcp_call_count,
        "top_loaded": top_loaded,
        "top_mcp_tools": top_mcp_tools,
        "by_agent": by_agent,
        "recalled_never_loaded": recalled_never_loaded,
        "unused_skills": unused_skills,
    }


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "name": row["name"],
        "description": row["description"],
        "path": row["path"],
        "skill_md_path": row["skill_md_path"],
        "version": row["version"],
        "tier": row["tier"],
        "category": row["category"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "agents": json.loads(row["agents_json"] or '["all"]'),
        "source_type": row["source_type"],
        "source_url": row["source_url"],
        "commit": row["commit_sha"],
        "content_hash": row["content_hash"],
        "body_preview": row["body_preview"],
        "is_symlink": bool(row["is_symlink"]),
        "symlink_target": row["symlink_target"],
        "status": row["status"],
        "enabled": bool(row["enabled"]),
        "scopes": (
            json.loads(row["scopes_json"])
            if row["scopes_json"] is not None
            else infer_skill_scopes(
                name=row["name"],
                category=row["category"],
                description=row["description"],
            )
        ),
    }
