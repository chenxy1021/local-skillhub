"""Hybrid skill search (FTS5 BM25 + CJK bigram + exact/token coverage + adaptive telemetry)."""

from __future__ import annotations

import math
import re
import sqlite3
from typing import Any

from skillhub.db import get_telemetry_weights, list_indexed_skills, tokenize_for_fts


def _extract_query_terms(query: str) -> list[str]:
    """Extract sanitized query terms for FTS5 OR matching (prevents FTS5 syntax errors)."""
    raw_tokens = tokenize_for_fts(query).split()
    seen: set[str] = set()
    terms: list[str] = []
    for tok in raw_tokens:
        # Keep only safe alnum / CJK characters
        clean = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", tok.lower())
        if not clean or clean in seen:
            continue
        seen.add(clean)
        terms.append(clean)
    return terms[:32]


def _build_fts_match_expr(terms: list[str]) -> str:
    if not terms:
        return ""
    # Quote every term individually so reserved words like AND/OR/NOT/NEAR cannot break FTS5
    return " OR ".join(f'"{t}"' for t in terms)


def search_skills(
    conn: sqlite3.Connection,
    query: str,
    agent: str = "unknown",
    limit: int = 5,
    include_disabled: bool = False,
    use_telemetry: bool = True,
) -> list[dict[str, Any]]:
    """Return top-K skills ranked by hybrid FTS5 BM25 + lexical/CJK coverage + telemetry."""
    query = (query or "").strip()
    limit = max(1, min(int(limit or 5), 25))
    all_candidates = list_indexed_skills(conn, agent=agent, include_disabled=include_disabled)
    if not all_candidates:
        return []
    if not query:
        return [
            {
                "name": s["name"],
                "description": s["description"],
                "tier": s["tier"],
                "category": s["category"],
                "path": s["path"],
                "status": s["status"],
                "enabled": s.get("enabled", True),
                "score": 1.0,
            }
            for s in all_candidates[:limit]
        ]

    by_name = {s["name"]: s for s in all_candidates}
    terms = _extract_query_terms(query)
    fts_scores: dict[str, float] = {}

    match_expr = _build_fts_match_expr(terms)
    if match_expr:
        try:
            # bm25() in SQLite FTS5 returns negative values (more negative = better match)
            rows = conn.execute(
                """
                SELECT name, bm25(skills_fts, 0.0, 6.0, 3.0, 2.0, 1.0) AS rank
                FROM skills_fts
                WHERE skills_fts MATCH ?
                ORDER BY rank ASC
                LIMIT 50
                """,
                (match_expr,),
            ).fetchall()
            if rows:
                # Convert BM25 ranks to positive normalized [0, 1] scores
                raw_vals = [max(0.0, -float(r["rank"])) for r in rows]
                max_val = max(raw_vals) if raw_vals else 1.0
                denom = max_val if max_val > 0 else 1.0
                for r, val in zip(rows, raw_vals):
                    if r["name"] in by_name:
                        fts_scores[r["name"]] = val / denom
        except sqlite3.OperationalError:
            fts_scores = {}

    telemetry_weights = get_telemetry_weights(conn, days=90) if use_telemetry else {}

    q_lower = query.lower()
    # Prefer multi-char terms for coverage so single CJK chars don't dominate over bigrams
    meaningful_terms = [t for t in terms if len(t) >= 2] or terms

    scored: list[tuple[float, dict[str, Any]]] = []
    for name, s in by_name.items():
        name_l = name.lower()
        desc_l = (s["description"] or "").lower()
        tags_l = " ".join(s.get("tags", [])).lower() + " " + (s.get("category") or "").lower()
        body_l = (s.get("body_preview") or "").lower()
        combined = f"{name_l} {desc_l} {tags_l} {body_l}"

        score = 0.0
        # 1. Exact / prefix name match boost
        if q_lower == name_l:
            score += 5.0
        elif name_l in q_lower or q_lower in name_l:
            score += 2.5

        # 2. Direct phrase substring match in description/tags
        if len(q_lower) >= 2 and q_lower in desc_l:
            score += 1.5

        # 3. FTS5 BM25 normalized score
        score += 2.2 * fts_scores.get(name, 0.0)

        # 4. Term coverage across name/description/tags/body
        if meaningful_terms:
            hits_name_desc = sum(1 for t in meaningful_terms if t in name_l or t in desc_l or t in tags_l)
            hits_any = sum(1 for t in meaningful_terms if t in combined)
            score += 1.8 * (hits_name_desc / len(meaningful_terms))
            score += 0.6 * (hits_any / len(meaningful_terms))

        if score > 0.05:
            # 5. Gentle adaptive telemetry adjustment (never overrides strong lexical matches)
            if use_telemetry and name in telemetry_weights:
                load_cnt, recall_cnt = telemetry_weights[name]
                if load_cnt > 0:
                    score += min(0.6, 0.2 * math.log1p(load_cnt))
                elif recall_cnt >= 5:
                    score = max(0.06, score - min(0.35, 0.05 * (recall_cnt - 4)))
            scored.append((round(score, 4), s))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"].lower()))
    results: list[dict[str, Any]] = []
    for score, s in scored[:limit]:
        results.append(
            {
                "name": s["name"],
                "description": s["description"],
                "tier": s["tier"],
                "category": s["category"],
                "path": s["path"],
                "status": s["status"],
                "enabled": s.get("enabled", True),
                "score": score,
            }
        )
    return results
