"""Weekday collection pipeline with independent commits per stage.

Each stage uses its own SQLite transaction so a later failure cannot roll back
collector_runs or newly stored jobs from an earlier stage.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any

from app.collectors.watchlist import run_all_collectors
from app.config import Settings, get_settings
from app.db import db_session, init_db, is_locked_error, utc_now_iso
from app.engine.actions import refresh_action_suggestions
from app.engine.apply_queue import process_apply_queue
from app.engine.ats_boards import pull_ats_boards
from app.engine.dedupe import dedupe_all_jobs
from app.engine.liveness import check_jobs_liveness
from app.engine.resolver import resolve_pending_job_urls
from app.engine.scorer import score_all_jobs

logger = logging.getLogger("jobhunt.pipeline")


def _record_pipeline_start(settings: Settings, trigger: str) -> int:
    with db_session(settings.db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO pipeline_runs (started_at, status, trigger, stages_json, message)
            VALUES (?, 'running', ?, '{}', '')
            """,
            (utc_now_iso(), trigger),
        )
        return int(cur.lastrowid or 0)


def _record_pipeline_finish(
    settings: Settings,
    run_id: int,
    status: str,
    stages: dict[str, Any],
    message: str,
) -> None:
    with db_session(settings.db_path) as conn:
        conn.execute(
            """
            UPDATE pipeline_runs
            SET finished_at = ?, status = ?, stages_json = ?, message = ?
            WHERE id = ?
            """,
            (utc_now_iso(), status, json.dumps(stages, default=str), message, run_id),
        )


def _run_stage(settings: Settings, name: str, fn: Any) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(5):
        try:
            with db_session(settings.db_path) as conn:
                result = fn(conn)
            if isinstance(result, dict):
                return {"ok": True, **result}
            return {"ok": True, "result": result}
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if is_locked_error(exc) and attempt < 4:
                logger.info("Pipeline stage %s waited for a busy database (attempt %s)", name, attempt + 1)
                time.sleep(0.25 * (attempt + 1))
                continue
            logger.exception("Pipeline stage %s failed", name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        except Exception as exc:
            logger.exception("Pipeline stage %s failed", name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if last_exc is not None:
        return {"ok": False, "error": f"{type(last_exc).__name__}: {last_exc}"}
    return {"ok": False, "error": "Pipeline stage failed"}


def run_collection_pipeline(
    settings: Settings | None = None,
    *,
    trigger: str = "manual",
    resolve_limit: int = 100,
    resolve_delay: float = 0.2,
    liveness_limit: int = 60,
    liveness_delay: float = 0.25,
    skip_liveness: bool = False,
    include_ats_boards: bool = True,
    include_apply_queue: bool = True,
) -> dict[str, Any]:
    """Find, dedupe and add roles, then stop browsing. Score and queue after that.

    Collection does not keep browsing job pages. Stages commit independently so a
    later failure cannot roll collector_runs back. Submission stays switched off
    unless AUTO_APPLY_ENABLED and AUTO_APPLY_REVIEWED are both true.
    """
    s = settings or get_settings()
    init_db(s)
    run_id = _record_pipeline_start(s, trigger)
    stages: dict[str, Any] = {}

    stages["collect"] = _run_stage(s, "collect", lambda conn: run_all_collectors(conn, settings=s))
    if include_ats_boards:
        stages["ats_boards"] = _run_stage(
            s,
            "ats_boards",
            lambda conn: pull_ats_boards(conn, settings=s, breadth="focused"),
        )
    stages["resolve"] = _run_stage(
        s,
        "resolve",
        lambda conn: resolve_pending_job_urls(conn, limit=resolve_limit, delay_seconds=resolve_delay),
    )
    stages["dedupe"] = _run_stage(s, "dedupe", lambda conn: dedupe_all_jobs(conn))
    if skip_liveness:
        stages["liveness"] = {"ok": True, "skipped": True}
    else:
        stages["liveness"] = _run_stage(
            s,
            "liveness",
            lambda conn: check_jobs_liveness(
                conn,
                limit=liveness_limit,
                delay_seconds=liveness_delay,
                only_unchecked=True,
            ),
        )
    stages["score"] = _run_stage(s, "score", lambda conn: score_all_jobs(conn, settings=s))
    if include_apply_queue:
        stages["apply_queue"] = _run_stage(
            s,
            "apply_queue",
            lambda conn: process_apply_queue(conn, settings=s),
        )

    failed = [name for name, result in stages.items() if not result.get("ok", False)]
    status = "ok" if not failed else "partial"
    collect = stages.get("collect") or {}
    score = stages.get("score") or {}
    message = (
        f"kept={collect.get('kept')} new={collect.get('new')} "
        f"strong={score.get('Strong fit')} failed_stages={','.join(failed) or 'none'}"
    )
    try:
        with db_session(s.db_path) as conn:
            refresh_action_suggestions(conn)
    except Exception:
        logger.exception("Could not refresh action suggestions after the job search")
    _record_pipeline_finish(s, run_id, status, stages, message)
    logger.info("Pipeline %s complete: %s", trigger, message)
    return {
        "run_id": run_id,
        "status": status,
        "failed_stages": failed,
        "collect": collect,
        "ats_boards": stages.get("ats_boards"),
        "resolve": stages.get("resolve"),
        "dedupe": stages.get("dedupe"),
        "liveness": stages.get("liveness"),
        "score": score,
        "apply_queue": stages.get("apply_queue"),
        "stages": stages,
    }
