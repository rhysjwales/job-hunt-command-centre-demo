"""Orchestrator for running all enabled public ATS watchlist boards and optional job-board APIs."""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx

from app.collectors.adzuna import fetch_adzuna_jobs
from app.collectors.ashby import fetch_ashby_board
from app.collectors.base import filter_and_store_jobs, log_collector_event
from app.collectors.greenhouse import fetch_greenhouse_board
from app.collectors.lever import fetch_lever_board
from app.collectors.reed import fetch_reed_jobs
from app.collectors.smartrecruiters import fetch_smartrecruiters_board
from app.config import USER_AGENT, Settings, get_settings, load_watchlist
from app.db import release_write, utc_now_iso


def run_all_collectors(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run all configured public ATS boards plus optional Adzuna/Reed queries (strictly HTTP GET)."""
    s = settings or get_settings()
    watchlist = load_watchlist(s)
    prefilter_cfg = watchlist.get("title_prefilter", {})
    boards = watchlist.get("boards", [])

    details: list[dict[str, Any]] = []
    totals: dict[str, Any] = {
        "boards_run": 0,
        "boards_failed": 0,
        "fetched": 0,
        "kept": 0,
        "dropped_non_uk": 0,
        "dropped_title_filter": 0,
        "new": 0,
        "updated": 0,
        "details": details,
    }

    own_client = client is None
    http = client or httpx.Client(timeout=20.0, headers={"User-Agent": USER_AGENT})
    try:
        for board in boards:
            if not board.get("enabled", True):
                continue
            provider = str(board.get("provider") or "").lower().strip()
            token = str(board.get("token") or "").strip()
            label = str(board.get("label") or token).strip()
            uk_only = bool(board.get("uk_only", True))
            started_at = utc_now_iso()
            release_write(conn)

            try:
                if provider == "greenhouse":
                    jobs = fetch_greenhouse_board(token, label=label, client=http)
                elif provider == "lever":
                    jobs = fetch_lever_board(token, label=label, client=http)
                elif provider == "ashby":
                    jobs = fetch_ashby_board(token, label=label, client=http)
                elif provider == "smartrecruiters":
                    jobs = fetch_smartrecruiters_board(
                        token,
                        label=label,
                        uk_only=uk_only,
                        prefilter_cfg=prefilter_cfg,
                        client=http,
                    )
                else:
                    log_collector_event(
                        conn,
                        provider or "unknown",
                        label,
                        started_at,
                        "skipped",
                        f"Unsupported provider: {provider}",
                    )
                    release_write(conn)
                    continue

                res = filter_and_store_jobs(
                    conn=conn,
                    collector=provider,
                    board_label=label,
                    jobs=jobs,
                    uk_only=uk_only,
                    prefilter_cfg=prefilter_cfg,
                    started_at=started_at,
                )
                totals["boards_run"] += 1
                for k in ("fetched", "kept", "dropped_non_uk", "dropped_title_filter", "new", "updated"):
                    totals[k] += res[k]
                totals["details"].append({"provider": provider, "label": label, "status": "ok", **res})
                release_write(conn)
            except Exception as exc:
                totals["boards_failed"] += 1
                msg = f"{type(exc).__name__}: {exc}"
                log_collector_event(conn, provider, label, started_at, "error", msg)
                totals["details"].append(
                    {"provider": provider, "label": label, "status": "error", "message": msg}
                )
                release_write(conn)

        # Optional Adzuna UK
        queries = watchlist.get("search_queries", [])
        if s.adzuna_app_id and s.adzuna_app_key:
            for q in queries:
                started_at = utc_now_iso()
                q_str = str(q.get("query") or "")
                q_loc = str(q.get("location") or "")
                try:
                    jobs = fetch_adzuna_jobs(q_str, q_loc, settings=s, client=http)
                    res = filter_and_store_jobs(
                        conn,
                        "adzuna",
                        f"{q_str} ({q_loc})",
                        jobs,
                        uk_only=True,
                        prefilter_cfg=prefilter_cfg,
                        started_at=started_at,
                    )
                    totals["boards_run"] += 1
                    for k in ("fetched", "kept", "dropped_non_uk", "dropped_title_filter", "new", "updated"):
                        totals[k] += res[k]
                    release_write(conn)
                except Exception as exc:
                    totals["boards_failed"] += 1
                    log_collector_event(conn, "adzuna", q_str, started_at, "error", str(exc))
                    release_write(conn)
        else:
            log_collector_event(
                conn, "adzuna", "Adzuna UK", utc_now_iso(), "skipped", "Adzuna search is not connected."
            )
            release_write(conn)

        # Optional Reed UK
        if s.reed_api_key:
            for q in queries:
                started_at = utc_now_iso()
                q_str = str(q.get("query") or "")
                q_loc = str(q.get("location") or "")
                try:
                    jobs = fetch_reed_jobs(q_str, q_loc, settings=s)
                    res = filter_and_store_jobs(
                        conn,
                        "reed",
                        f"{q_str} ({q_loc})",
                        jobs,
                        uk_only=True,
                        prefilter_cfg=prefilter_cfg,
                        started_at=started_at,
                    )
                    totals["boards_run"] += 1
                    for k in ("fetched", "kept", "dropped_non_uk", "dropped_title_filter", "new", "updated"):
                        totals[k] += res[k]
                    release_write(conn)
                except Exception as exc:
                    totals["boards_failed"] += 1
                    log_collector_event(conn, "reed", q_str, started_at, "error", str(exc))
                    release_write(conn)
        else:
            log_collector_event(
                conn, "reed", "Reed UK", utc_now_iso(), "skipped", "Reed search is not connected."
            )
            release_write(conn)
    finally:
        if own_client:
            http.close()

    return totals
