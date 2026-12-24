"""Hybrid skill search (FTS5 candidate pruning + bilingual bridge + project-context applicability)."""

from __future__ import annotations

import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from skillhub.context import (
    detect_project_context,
    expand_bilingual_terms,
    extract_query_scopes,
    is_skill_applicable,
)
from skillhub.db import (
    fetch_search_candidates,
    get_telemetry_weights,
    list_indexed_skills,
    tokenize_for_fts,
)


def _extract_query_terms(query: str) -> list[str]:
    """Extract sanitized query terms for FTS5 OR matching (prevents FTS5 syntax errors)."""
    raw_tokens = tokenize_for_fts(query).split()
    seen: set[str] = set()
    terms: list[str] = []
    for tok in raw_tokens:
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
    cwd: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return top-K skills ranked by FTS5 candidate pruning + lexical coverage + project-context applicability."""
    query = (query or "").strip()
    limit = max(1, min(int(limit or 5), 25))
    project_ctx = detect_project_context(cwd)
    local_skills = project_ctx.local_skills if project_ctx else frozenset()

    if not query:
        all_candidates = list_indexed_skills(conn, agent=agent, include_disabled=include_disabled)
        active_scopes = project_ctx.scopes if project_ctx else frozenset()
        ordered = sorted(
            all_candidates,
            key=lambda s: (
                0 if is_skill_applicable(s["name"], s.get("scopes") or [], active_scopes, local_skills) else 1,
                s["name"].lower(),
            ),
        )
        return [
            {
                "name": s["name"],
                "description": s["description"],
                "tier": s["tier"],
                "category": s["category"],
                "path": s["path"],
                "status": s["status"],
                "enabled": s.get("enabled", True),
                "scope_match": is_skill_applicable(s["name"], s.get("scopes") or [], active_scopes, local_skills),
                "score": 1.0,
            }
            for s in ordered[:limit]
        ]

    base_terms = _extract_query_terms(query)
    bridged_terms = expand_bilingual_terms(query)
    fts_terms: list[str] = []
    seen_terms: set[str] = set()
    for t in (*base_terms, *bridged_terms):
        if t not in seen_terms:
            seen_terms.add(t)
            fts_terms.append(t)
    fts_terms = fts_terms[:40]

    q_lower = query.lower()
    match_expr = _build_fts_match_expr(fts_terms)

    # Fast path: fetch only FTS5 + name/desc-matched candidates instead of scanning all skills
    candidates, fts_scores = fetch_search_candidates(
        conn,
        match_expr=match_expr,
        q_lower=q_lower,
        agent=agent,
        include_disabled=include_disabled,
        limit=max(80, limit * 10),
    )
    if not candidates:
        return []

    query_scopes = extract_query_scopes(query)
    active_scopes = (project_ctx.scopes if project_ctx else frozenset()) | query_scopes
    telemetry_weights = get_telemetry_weights(conn, days=90) if use_telemetry else {}

    # Prefer multi-char terms for coverage so single CJK chars don't dominate over bigrams
    meaningful_terms = [t for t in fts_terms if len(t) >= 2] or fts_terms

    applicable_scored: list[tuple[float, dict[str, Any]]] = []
    fallback_scored: list[tuple[float, dict[str, Any]]] = []

    for s in candidates:
        name = s["name"]
        name_l = name.lower()
        desc_l = (s["description"] or "").lower()
        tags_l = " ".join(s.get("tags", [])).lower() + " " + (s.get("category") or "").lower()
        body_l = (s.get("body_preview") or "").lower()
        combined = f"{name_l} {desc_l} {tags_l} {body_l}"

        score = 0.0
        # 1. Exact / prefix name match
        if q_lower == name_l:
            score += 5.0
        elif name_l in q_lower or q_lower in name_l:
            score += 2.5

        # 2. Direct phrase substring match in description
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

        if score <= 0.05:
            continue

        # 5. Gentle adaptive telemetry adjustment (never overrides strong lexical matches)
        if use_telemetry and name in telemetry_weights:
            load_cnt, recall_cnt = telemetry_weights[name]
            if load_cnt > 0:
                score += min(0.6, 0.2 * math.log1p(load_cnt))
            elif recall_cnt >= 5:
                score = max(0.06, score - min(0.35, 0.05 * (recall_cnt - 4)))

        applicable = (
            q_lower == name_l
            or is_skill_applicable(name, s.get("scopes") or [], active_scopes, local_skills)
        )
        rounded = round(score, 4)
        if applicable:
            applicable_scored.append((rounded, s))
        else:
            fallback_scored.append((rounded, s))

    # Structural applicability partition: applicable candidates are never crowded out
    # by out-of-scope platform/engine skills; fallback is used only when 0 applicable match.
    chosen = applicable_scored if applicable_scored else fallback_scored
    is_applicable_result = bool(applicable_scored)
    chosen.sort(key=lambda pair: (-pair[0], pair[1]["name"].lower()))

    results: list[dict[str, Any]] = []
    for score, s in chosen[:limit]:
        results.append(
            {
                "name": s["name"],
                "description": s["description"],
                "tier": s["tier"],
                "category": s["category"],
                "path": s["path"],
                "status": s["status"],
                "enabled": s.get("enabled", True),
                "scope_match": is_applicable_result,
                "score": score,
            }
        )
    return results
