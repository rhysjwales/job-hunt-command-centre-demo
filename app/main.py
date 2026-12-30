"""FastAPI web application for Job-Hunt Command Centre (strictly private, draft and export only)."""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlencode

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware

from app.collectors.email_parser import (
    confirm_email_proposal,
    dismiss_email_proposal,
    fetch_imap_emails_readonly,
    ingest_parsed_email,
    parse_eml_bytes,
    parse_pasted_email_text,
)
from app.config import (
    BANNER_TEXT,
    get_settings,
    load_scoring,
    load_watchlist,
    save_yaml_file,
)
from app.db import build_fts_query, db_read_session, db_session, init_db, is_locked_error
from app.display import register_display_filters
from app.engine.actions import (
    action_calendar_ics,
    attach_action_flags,
    confirm_action,
    create_action,
    deadline_from_form,
    dismiss_action,
    grouped_open_actions,
    list_actions,
    list_family_actions,
    mark_action_done,
    mark_action_not_needed,
    refresh_action_suggestions,
    snooze_action,
    suggest_gemini_actions_for_application,
)
from app.engine.application_view import (
    application_timeline,
    contact_events_for_application,
    cv_sent_for_application,
    interview_details,
    likely_duplicate_applications,
    matched_job_for_application,
)
from app.engine.apply_queue import (
    close_stale_queue_entries,
    list_queue,
    mark_manual_contact,
    process_apply_queue,
)
from app.engine.board_cleanup import (
    CLEANUP_MODES,
    apply_cleanup,
    cleanup_summary,
    delete_job_leads,
    preview_cleanup,
)
from app.engine.context import answer_open_question, list_open_questions, load_known_answers
from app.engine.cv_guard import (
    application_cv_record,
    create_or_link_job_for_application,
    job_tailored_cv,
    list_cv_issues,
    matched_job_id_for_application,
    save_application_notes_and_cv,
    save_manual_cv_upload,
    set_legacy_generic_cv,
    stored_cv_for_application,
    stored_cv_for_job,
)
from app.engine.dedupe import dedupe_all_jobs
from app.engine.drafts import load_job_drafts, prepare_job_drafts
from app.engine.funnel import compute_funnel
from app.engine.gemini import get_daily_usage
from app.engine.importer import import_all_seed_data
from app.engine.insights import compute_insights
from app.engine.learner import (
    apply_all_proposals,
    apply_or_dismiss_proposal,
    compute_analytics,
)
from app.engine.liveness import check_jobs_liveness
from app.engine.normalize import classify_apply_path
from app.engine.pipeline import run_collection_pipeline
from app.engine.scorer import score_all_jobs, score_one_job
from app.engine.submit import submission_gate
from app.exports.csv_export import export_applications_csv_text
from app.exports.cv_pack import generate_tailored_pack
from app.exports.followups import (
    archive_stale_followup,
    get_followup_buckets,
    mark_application_followed_up,
)
from app.exports.jobcentre import generate_jobcentre_report
from app.integrations.gmail_api import sync_gmail_messages
from app.integrations.sheets_tracker import (
    TAB_APPLIED,
    TAB_IN_PROGRESS,
    TAB_REJECTED,
    approve_and_apply_writeback,
    cancel_writeback,
    get_latest_sheets_status,
    preview_writeback,
    queue_new_application,
    queue_status_update,
    sync_google_sheet,
)
from app.routes_v3 import register_jobcentre_v3
from app.routes_v3 import router as v3_router
from app.scheduler import build_scheduler

APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))


def _template_ctx(request: Request, active_nav: str, **extra: Any) -> dict[str, Any]:
    return {
        "request": request,
        "active_nav": active_nav,
        "banner_text": BANNER_TEXT,
        **extra,
    }


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _format_salary_display(job: dict[str, Any]) -> str:
    smin = job.get("salary_min")
    smax = job.get("salary_max")
    period = job.get("salary_period") or "unknown"
    curr = str(job.get("salary_currency") or "GBP").upper()
    sym = "$" if curr == "USD" else ("€" if curr == "EUR" else "£")
    est = " (est)" if job.get("salary_estimated") else ""
    if smin is None and smax is None:
        return "Salary not listed"
    if period == "day":
        if smin and smax and smin != smax:
            return f"{sym}{int(smin)}-{sym}{int(smax)}/day{est}"
        val = int(smax or smin or 0)
        return f"{sym}{val}/day{est}"
    if period == "hour":
        if smin and smax and smin != smax:
            return f"{sym}{smin:.2f}-{sym}{smax:.2f}/hr{est}"
        val_f = float(smax or smin or 0.0)
        return f"{sym}{val_f:.2f}/hr{est}"
    if smin and smax and smin != smax:
        return f"{sym}{int(smin):,}-{sym}{int(smax):,}{est}"
    val = int(smax or smin or 0)
    return f"{sym}{val:,}{est}"


templates.env.filters["salary_fmt"] = _format_salary_display
register_display_filters(templates.env)


_startup_work_done = threading.Event()


def wait_for_startup_work(timeout: float = 5.0) -> bool:
    """Wait until background startup work finishes. Used by tests, not by page loads."""
    return _startup_work_done.wait(timeout=timeout)


def _run_startup_work(settings: Any) -> None:
    try:
        with db_session(settings.db_path) as conn:
            close_stale_queue_entries(conn)
            refresh_action_suggestions(conn)
    except Exception:
        logging.getLogger("jobhunt.web").exception("Could not refresh action suggestions at startup")
    finally:
        _startup_work_done.set()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    init_db(settings)
    _startup_work_done.clear()
    threading.Thread(
        target=_run_startup_work,
        args=(settings,),
        name="startup-refresh",
        daemon=True,
    ).start()
    scheduler = None
    if settings.scheduler_enabled and os.getenv("PYTEST_CURRENT_TEST") is None:
        scheduler = build_scheduler(settings)
        scheduler.start()
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)


app = FastAPI(
    title="Job-Hunt Command Centre",
    description="Private self-hosted job-search workspace for Alex Morgan (draft and export only).",
    lifespan=lifespan,
)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.exception_handler(sqlite3.OperationalError)
async def database_locked_handler(_request: Request, exc: sqlite3.OperationalError) -> JSONResponse:
    if is_locked_error(exc):
        return JSONResponse({"detail": "App busy, try again in a moment"}, status_code=503)
    raise exc


app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")

_JOB_LIST_COLUMNS = """
    j.id, j.source, j.url, j.title, j.company, j.location, j.work_mode,
    j.salary_min, j.salary_max, j.salary_period, j.salary_currency, j.salary_estimated, j.salary_raw,
    j.posted_date, j.first_seen, j.liveness_status, j.dedupe_status, j.dedupe_match_label,
    j.dedupe_similarity, j.dedupe_override, j.user_status, j.fit_score, j.recommendation,
    j.role_family, j.red_flags_json
"""
_APP_LIST_COLUMNS = """
    a.id, a.hunt_number, a.date_applied, a.date_applied_raw, a.employer, a.role, a.role_family,
    a.reference, a.location_work_pattern, a.type_pay_raw, a.applied_via_raw, a.source_board,
    a.outcome_category, a.status_raw, a.cv_filename, a.notes, a.legacy_generic_cv
"""


# ==================== DASHBOARD ====================


def _last_search_status(conn: Any) -> dict[str, Any]:
    pipeline = conn.execute("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 1").fetchone()
    collector = conn.execute(
        "SELECT * FROM collector_runs ORDER BY COALESCE(finished_at, started_at) DESC LIMIT 1"
    ).fetchone()
    chosen = None
    source = ""
    if pipeline and collector:
        pipe_when = str(pipeline["finished_at"] or pipeline["started_at"] or "")
        coll_when = str(collector["finished_at"] or collector["started_at"] or "")
        if pipe_when >= coll_when:
            chosen, source = pipeline, "pipeline"
        else:
            chosen, source = collector, "collector"
    elif pipeline:
        chosen, source = pipeline, "pipeline"
    elif collector:
        chosen, source = collector, "collector"
    if not chosen:
        return {
            "recorded": False,
            "when": "",
            "overdue": True,
            "label": "No job search has been recorded yet. Collection is overdue.",
        }
    when = str(chosen["finished_at"] or chosen["started_at"] or "")
    overdue = True
    try:
        from datetime import UTC, datetime, timedelta

        parsed = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        overdue = datetime.now(UTC) - parsed > timedelta(hours=36)
    except ValueError:
        overdue = True
    label = f"Last job search: {when}."
    if overdue:
        label = f"Last job search: {when}. Collection is overdue."
    return {"recorded": True, "when": when, "overdue": overdue, "label": label, "source": source}


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        open_actions = list_actions(conn, statuses=("open",))
        suggested_actions = list_actions(conn, statuses=("suggested",))
        action_groups = grouped_open_actions(open_actions + suggested_actions)
        action_applications = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, role, employer
                FROM applications
                WHERE outcome_category NOT IN ('rejected', 'withdrawn', 'closed')
                ORDER BY employer, role, id
                """
            ).fetchall()
        ]
        apps_count = int(conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0])
        shortlist_count = int(
            conn.execute("SELECT COUNT(*) FROM tracker_items WHERE list_type = 'shortlist'").fetchone()[0]
        )
        not_applying_count = int(
            conn.execute("SELECT COUNT(*) FROM tracker_items WHERE list_type = 'not_applying'").fetchone()[0]
        )
        new_jobs = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE dedupe_status = 'new' OR dedupe_override = 1"
            ).fetchone()[0]
        )
        strong_fits = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE recommendation = 'Strong fit'
                  AND (dedupe_status = 'new' OR dedupe_override = 1)
                  AND user_status != 'dismissed'
                """
            ).fetchone()[0]
        )
        good_fits = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE recommendation = 'Good fit'
                  AND (dedupe_status = 'new' OR dedupe_override = 1)
                  AND user_status != 'dismissed'
                """
            ).fetchone()[0]
        )
        dups_hidden = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE dedupe_status != 'new' AND dedupe_override = 0"
            ).fetchone()[0]
        )
        red_flag_rejects = int(
            conn.execute("SELECT COUNT(*) FROM jobs WHERE recommendation = 'Reject (red flag)'").fetchone()[0]
        )
        pending_emails = int(
            conn.execute("SELECT COUNT(*) FROM email_proposals WHERE status = 'pending'").fetchone()[0]
        )
        due_followups = len(get_followup_buckets(conn)["actionable"])
        open_questions = list_open_questions(conn)
        queue_items = list_queue(conn)
        paused_queue = [item for item in queue_items if item.get("status") == "paused"]
        ready_queue = [item for item in queue_items if item.get("status") != "paused"]
        recent_apps = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT {_APP_LIST_COLUMNS}
                FROM applications a
                ORDER BY COALESCE(a.date_applied, '') DESC, a.id DESC
                LIMIT 8
                """
            ).fetchall()
        ]
        attach_action_flags(conn, recent_apps)
        last_search = _last_search_status(conn)

        top_jobs = []
        for r in conn.execute(
            f"""
            SELECT {_JOB_LIST_COLUMNS}
            FROM jobs j
            WHERE (j.dedupe_status = 'new' OR j.dedupe_override = 1)
              AND j.user_status != 'dismissed'
              AND j.recommendation IN ('Strong fit', 'Good fit')
            ORDER BY j.fit_score DESC, j.id DESC
            LIMIT 8
            """
        ).fetchall():
            item = dict(r)
            item["apply_path"] = classify_apply_path(
                str(item.get("source") or ""), str(item.get("url") or "")
            )
            top_jobs.append(item)
        recent_runs = [
            dict(r) for r in conn.execute("SELECT * FROM collector_runs ORDER BY id DESC LIMIT 8").fetchall()
        ]
        sheets_status = get_latest_sheets_status(conn, settings=settings)

        interview_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM applications WHERE outcome_category IN ('interview', 'in_progress', 'offer')"
            ).fetchone()[0]
        )
        interview_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, role, employer
                FROM applications
                WHERE outcome_category IN ('interview', 'in_progress', 'offer')
                ORDER BY id DESC
                LIMIT 5
                """
            ).fetchall()
        ]
        cv_issues = list_cv_issues(conn)
        cv_issue_count = int(cv_issues["total"])
    reserved_lines: list[dict[str, str]] = []
    if open_questions:
        reserved_lines.append(
            {"text": f"{len(open_questions)} screening question(s) to answer", "href": "/needs"}
        )
    if pending_emails:
        reserved_lines.append({"text": f"{pending_emails} employer email(s) to review", "href": "/needs"})
    daily_limit = 8
    earlier_limit = max(0, daily_limit - len(reserved_lines))
    daily_list: list[dict[str, str]] = []
    for item in open_actions:
        if item.get("group") in ("overdue", "today", "soon") or not item.get("deadline"):
            daily_list.append(
                {
                    "text": f"{item.get('task')}: {item.get('role')}",
                    "href": f"/applications/{item.get('application_id')}",
                }
            )
        if len(daily_list) >= earlier_limit:
            break
    for item in suggested_actions:
        if len(daily_list) >= earlier_limit:
            break
        daily_list.append(
            {
                "text": f"Review a suggestion for {item.get('role')}",
                "href": f"/applications/{item.get('application_id')}",
            }
        )
    for row in interview_rows:
        if len(daily_list) >= earlier_limit:
            break
        daily_list.append(
            {
                "text": f"Interview or conversation: {row.get('role')}",
                "href": f"/applications/{row.get('id')}",
            }
        )
    daily_list.extend(reserved_lines)
    daily_list = daily_list[:daily_limit]
    if cv_issue_count:
        daily_list.append({"text": f"{cv_issue_count} CV problem(s) to fix", "href": "/cv-issues"})
        daily_list = daily_list[:daily_limit]
    needs_count = pending_emails + len(open_questions) + len(paused_queue) + interview_count
    stats = {
        "applications": apps_count,
        "shortlist": shortlist_count,
        "not_applying": not_applying_count,
        "new_jobs": new_jobs,
        "strong_fits": strong_fits,
        "good_fits": good_fits,
        "dups_hidden": dups_hidden,
        "red_flag_rejects": red_flag_rejects,
        "pending_emails": pending_emails,
        "due_followups": due_followups,
        "open_questions": len(open_questions),
        "paused_queue": len(paused_queue),
        "needs_count": needs_count,
        "ready_queue": len(ready_queue),
        "interviews": interview_count,
        "open_actions": len(open_actions),
        "suggested_actions": len(suggested_actions),
        "cv_issues": cv_issue_count,
    }
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        _template_ctx(
            request,
            "today",
            stats=stats,
            top_jobs=top_jobs,
            recent_apps=recent_apps,
            recent_runs=recent_runs,
            sheets_status=sheets_status,
            open_questions=open_questions[:5],
            paused_queue=paused_queue[:5],
            queue_preview=queue_items[:5],
            last_search=last_search,
            submission=submission_gate(settings),
            open_actions=open_actions,
            action_groups=action_groups,
            suggested_actions=suggested_actions,
            daily_list=daily_list,
            cv_issue_count=cv_issue_count,
            action_applications=action_applications,
            form_application_id=request.query_params.get("application_id", ""),
            form_task=request.query_params.get("task", ""),
            form_deadline_date=request.query_params.get("deadline_date", ""),
            form_deadline_time=request.query_params.get("deadline_time", ""),
            form_link=request.query_params.get("link", ""),
            flash_msg=msg,
        ),
    )


@app.post("/api/sheets/sync")
def api_sheets_sync(request: Request) -> Response:
    """Read-only pull from Google Sheets tracker into local SQLite."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = sync_google_sheet(conn, settings=settings)
        if res.get("ok"):
            dedupe_all_jobs(conn)
            score_all_jobs(conn, settings=settings)
            refresh_action_suggestions(conn)
    if request.headers.get("HX-Request"):
        from app.display import plain_sync_message

        cls = "alert-ok" if res.get("ok") else "alert-err"
        return HTMLResponse(
            f"<div class='alert-box {cls}'>{html_lib.escape(plain_sync_message(res.get('message', '')))}</div>"
        )
    status_code = 200 if res.get("ok") else 400
    return JSONResponse(content=res, status_code=status_code)


@app.post("/api/sheets/writeback/{queue_id}/preview")
def api_sheets_writeback_preview(request: Request, queue_id: int) -> Response:
    """Strictly read-only dry-run diff preview for a staged write-back item."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = preview_writeback(conn, queue_id=queue_id, settings=settings)
    if request.headers.get("HX-Request"):
        if not res.get("ok"):
            return HTMLResponse(
                f"<div class='alert-box alert-err'>{html_lib.escape(str(res.get('message', '')))}</div>"
            )
        rows_html = []
        for ch in res.get("changes", []):
            rows_html.append(
                f"<tr><td>{html_lib.escape(str(ch.get('tab', '')))}</td>"
                f"<td>{html_lib.escape(str(ch.get('row_number', '')))}</td>"
                f"<td>{html_lib.escape(str(ch.get('column', '')))} ({html_lib.escape(str(ch.get('header', '')))})</td>"
                f"<td>{html_lib.escape(str(ch.get('current_value', '')))}</td>"
                f"<td><strong>{html_lib.escape(str(ch.get('proposed_value', '')))}</strong></td></tr>"
            )
        table = (
            "<div class='alert-box alert-ok'>"
            f"<strong>{html_lib.escape(str(res.get('message', '')))}</strong>"
            "<table><thead><tr><th>Tab</th><th>Row</th><th>Column</th><th>Current</th><th>Proposed</th></tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table></div>"
        )
        return HTMLResponse(table)
    status_code = 200 if res.get("ok") else 400
    return JSONResponse(content=res, status_code=status_code)


@app.post("/api/sheets/writeback/{queue_id}/apply")
def api_sheets_writeback_apply(
    request: Request,
    queue_id: int,
    confirm: bool = Form(default=False),
) -> Response:
    """Explicit human-approved apply of a previewed write-back item (refuses without allow flag and confirm)."""
    settings = get_settings()
    confirmed = bool(confirm) or request.query_params.get("confirm", "").lower() in ("1", "true", "yes")
    with db_session(settings.db_path) as conn:
        res = approve_and_apply_writeback(conn, queue_id=queue_id, confirm=confirmed, settings=settings)
    if request.headers.get("HX-Request"):
        cls = "alert-ok" if res.get("ok") else "alert-err"
        return HTMLResponse(
            f"<div class='alert-box {cls}'>{html_lib.escape(str(res.get('message', '')))}</div>"
        )
    if res.get("ok"):
        code = 200
    elif res.get("status") == "refused":
        code = 403
    elif res.get("status") == "conflict":
        code = 409
    elif res.get("status") == "not_found":
        code = 404
    else:
        code = 400
    return JSONResponse(content=res, status_code=code)


@app.post("/api/sheets/writeback/{queue_id}/cancel")
def api_sheets_writeback_cancel(request: Request, queue_id: int) -> Response:
    """Cancel a staged write-back item locally."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = cancel_writeback(conn, queue_id=queue_id)
    if request.headers.get("HX-Request"):
        cls = "alert-ok" if res.get("ok") else "alert-err"
        return HTMLResponse(
            f"<div class='alert-box {cls}'>{html_lib.escape(str(res.get('message', '')))}</div>"
        )
    code = 200 if res.get("ok") else (404 if res.get("status") == "not_found" else 400)
    return JSONResponse(content=res, status_code=code)


@app.post("/actions/import", response_class=HTMLResponse)
def action_import(request: Request) -> Response:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        summary = import_all_seed_data(conn, settings=settings)
        dedupe_all_jobs(conn)
        score_all_jobs(conn, settings=settings)
        refresh_action_suggestions(conn)
    app_rows = summary.get("applications_log", {}).get("rows_read", 0)
    sl_rows = summary.get("shortlist", {}).get("rows_read", 0)
    na_rows = summary.get("not_applying", {}).get("rows_read", 0)
    msg = f"Tracker imported: {app_rows} applications, {sl_rows} shortlist, {na_rows} not applying."
    if request.headers.get("HX-Request"):
        return HTMLResponse(f"<div class='alert-box alert-ok'>{msg}</div>")
    return RedirectResponse("/", status_code=303)


@app.post("/actions/collect", response_class=HTMLResponse)
def action_collect(request: Request) -> Response:
    settings = get_settings()
    result = run_collection_pipeline(
        settings,
        trigger="dashboard",
        resolve_limit=50,
        resolve_delay=0.15,
        liveness_limit=30,
        liveness_delay=0.15,
        include_ats_boards=True,
        include_apply_queue=True,
    )
    collect = result.get("collect") or {}
    live_res = result.get("liveness") or {}
    score_res = result.get("score") or {}
    msg = (
        f"Job search finished: {collect.get('boards_run', 0)} board(s), fetched {collect.get('fetched', 0)}, "
        f"kept {collect.get('kept', 0)} ({collect.get('new', 0)} new), liveness checked {live_res.get('checked', 0)} "
        f"({live_res.get('live', 0)} live, {live_res.get('closed', 0)} closed), "
        f"Strong fit: {score_res.get('Strong fit', 0)}. Status: {result.get('status')}."
    )
    if result.get("failed_stages"):
        msg += (
            " Later stages failed: " + ", ".join(result["failed_stages"]) + ". Collection results were kept."
        )
    if request.headers.get("HX-Request"):
        return HTMLResponse(f"<div class='alert-box alert-ok'>{msg}</div>")
    return RedirectResponse("/", status_code=303)


@app.post("/actions/liveness", response_class=HTMLResponse)
def action_liveness(request: Request) -> Response:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = check_jobs_liveness(conn, limit=15, delay_seconds=0.25)
        score_all_jobs(conn, settings=settings)
    msg = f"Liveness checked {res['checked']} job(s): {res['live']} live, {res['closed']} closed, {res['unknown']} unknown."
    if request.headers.get("HX-Request"):
        return HTMLResponse(f"<div class='alert-box alert-ok'>{msg}</div>")
    return RedirectResponse("/", status_code=303)


# ==================== JOBS ====================

JOBS_PAGE_SIZE = 250


@app.get("/jobs", response_class=HTMLResponse)
def jobs_list(
    request: Request,
    q: str = Query(default=""),
    recommendation: str = Query(default=""),
    role_family: str = Query(default=""),
    work_mode: str = Query(default=""),
    user_status: str = Query(default=""),
    show_duplicates: bool = Query(default=False),
    apply_path: str = Query(default=""),
    sort: str = Query(default="score"),
    show_all: bool = Query(default=False),
    page: int = Query(default=1),
    msg: str = Query(default=""),
) -> HTMLResponse:
    settings = get_settings()
    if apply_path:
        show_all = True

    clauses: list[str] = []
    params: list[Any] = []

    if not show_duplicates:
        clauses.append("(j.dedupe_status = 'new' OR j.dedupe_override = 1)")
    if recommendation:
        clauses.append("j.recommendation = ?")
        params.append(recommendation)
    elif not show_all and not q.strip() and not user_status:
        clauses.append("j.recommendation IN ('Strong fit', 'Good fit')")
    if role_family:
        clauses.append("j.role_family = ?")
        params.append(role_family)
    if work_mode:
        clauses.append("j.work_mode = ?")
        params.append(work_mode)
    if user_status:
        clauses.append("j.user_status = ?")
        params.append(user_status)
    else:
        clauses.append("j.user_status != 'dismissed'")

    join_sql = ""
    if q.strip():
        fts_q = build_fts_query(q.strip())
        if fts_q:
            join_sql = "JOIN jobs_fts f ON f.rowid = j.id"
            clauses.append("jobs_fts MATCH ?")
            params.append(fts_q)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    order_map = {
        "score": "j.fit_score DESC, j.id DESC",
        "newest": "COALESCE(j.posted_date, j.first_seen) DESC, j.fit_score DESC",
        "company": "j.company ASC, j.fit_score DESC",
    }
    order_sql = order_map.get(sort, order_map["score"])

    with db_session(settings.db_path) as conn:
        cleanup = cleanup_summary(conn)
        dismissed_count = int(
            conn.execute("SELECT COUNT(*) FROM jobs WHERE user_status = 'dismissed'").fetchone()[0]
        )
        hidden_duplicate_count = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE user_status != 'dismissed'
                  AND dedupe_status != 'new'
                  AND dedupe_override = 0
                """
            ).fetchone()[0]
        )
        rows = conn.execute(
            f"SELECT {_JOB_LIST_COLUMNS} FROM jobs j {join_sql} {where_sql} ORDER BY {order_sql}",
            params,
        ).fetchall()
        matched = []
        for r in rows:
            item = dict(r)
            item["red_flags"] = _safe_json_loads(item.get("red_flags_json"), [])
            item["apply_path"] = classify_apply_path(
                str(item.get("source") or ""), str(item.get("url") or "")
            )
            if apply_path == "direct" and item["apply_path"] != "direct_ats":
                continue
            matched.append(item)

    matching_count = len(matched)
    page_count = max(1, (matching_count + JOBS_PAGE_SIZE - 1) // JOBS_PAGE_SIZE) if matching_count else 1
    page = min(max(1, page), page_count)
    start = (page - 1) * JOBS_PAGE_SIZE
    jobs = matched[start : start + JOBS_PAGE_SIZE]
    page_start = start + 1 if jobs else 0
    page_end = start + len(jobs)

    query: dict[str, str] = {}
    if show_all:
        query["show_all"] = "true"
    if q.strip():
        query["q"] = q.strip()
    if recommendation:
        query["recommendation"] = recommendation
    if role_family:
        query["role_family"] = role_family
    if work_mode:
        query["work_mode"] = work_mode
    if user_status:
        query["user_status"] = user_status
    if show_duplicates:
        query["show_duplicates"] = "true"
    if apply_path:
        query["apply_path"] = apply_path
    if sort and sort != "score":
        query["sort"] = sort
    jobs_query = urlencode(query)

    filters_are_default = (
        not q.strip()
        and not recommendation
        and not role_family
        and not work_mode
        and not user_status
        and not show_duplicates
        and not apply_path
    )
    return templates.TemplateResponse(
        request,
        "jobs.html",
        _template_ctx(
            request,
            "jobs",
            jobs=jobs,
            q=q,
            recommendation=recommendation,
            role_family=role_family,
            work_mode=work_mode,
            user_status=user_status,
            show_duplicates=show_duplicates,
            apply_path=apply_path,
            sort=sort,
            show_all=show_all,
            flash_msg=msg,
            cleanup=cleanup,
            dismissed_count=dismissed_count,
            hidden_duplicate_count=hidden_duplicate_count,
            filters_are_default=filters_are_default,
            matching_count=matching_count,
            page=page,
            page_count=page_count,
            page_start=page_start,
            page_end=page_end,
            jobs_page_size=JOBS_PAGE_SIZE,
            jobs_query=jobs_query,
        ),
    )


def _cleanup_message(res: dict[str, Any], label: str) -> str:
    n = int(res["deleted"])
    msg = f"{label}: deleted {n} job lead{'s' if n != 1 else ''}."
    skipped = int(res.get("skipped_protected", 0))
    if skipped:
        msg += (
            f" Skipped {skipped} lead{'s' if skipped != 1 else ''} already moved into an application stage."
        )
    msg += " Your applications and Google Sheets were not changed."
    return msg


@app.post("/jobs/delete-selected")
def jobs_delete_selected(job_ids: list[int] = Form(default=[])) -> RedirectResponse:
    """Bulk delete explicitly ticked job leads (local SQLite only)."""
    settings = get_settings()
    if not job_ids:
        return RedirectResponse(f"/jobs?msg={quote_plus('No job leads were selected.')}", status_code=303)
    with db_session(settings.db_path) as conn:
        res = delete_job_leads(conn, job_ids)
    return RedirectResponse(f"/jobs?msg={quote_plus(_cleanup_message(res, 'Bulk delete'))}", status_code=303)


@app.post("/jobs/{job_id}/delete")
def jobs_delete_one(job_id: int, return_to: str = Form(default="/jobs")) -> RedirectResponse:
    """Delete one job lead (local SQLite only)."""
    settings = get_settings()
    target = "/kanban" if return_to == "/kanban" else "/jobs"
    with db_session(settings.db_path) as conn:
        res = delete_job_leads(conn, [job_id])
    if res["deleted"] == 0 and not res["skipped_protected"]:
        msg = "That job lead no longer exists."
    else:
        msg = _cleanup_message(res, "Delete")
    return RedirectResponse(f"{target}?msg={quote_plus(msg)}", status_code=303)


@app.get("/jobs/cleanup/preview", response_class=HTMLResponse)
def jobs_cleanup_preview(request: Request, mode: str = Query(default="bad")) -> HTMLResponse:
    """Show exactly which job leads a clean-up would delete before anything is removed."""
    if mode not in CLEANUP_MODES:
        raise HTTPException(status_code=400, detail="Unknown clean-up mode")
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        preview = preview_cleanup(conn, mode)
        applications_total = int(conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0])
    return templates.TemplateResponse(
        request,
        "jobs_cleanup_preview.html",
        _template_ctx(request, "jobs", preview=preview, applications_total=applications_total),
    )


@app.post("/jobs/cleanup/apply")
def jobs_cleanup_apply(mode: str = Form(default="bad"), confirm: str = Form(default="")) -> RedirectResponse:
    """Delete the previewed bad job leads after explicit confirmation (local SQLite only)."""

    if mode not in CLEANUP_MODES:
        raise HTTPException(status_code=400, detail="Unknown clean-up mode")
    if confirm != "yes":
        return RedirectResponse(f"/jobs/cleanup/preview?mode={mode}", status_code=303)
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = apply_cleanup(conn, mode)
    msg = _cleanup_message(res, CLEANUP_MODES[mode])
    return RedirectResponse(f"/jobs?msg={quote_plus(msg)}", status_code=303)


@app.get("/api/jobs/cleanup/preview")
def api_jobs_cleanup_preview(mode: str = Query(default="bad")) -> JSONResponse:
    if mode not in CLEANUP_MODES:
        raise HTTPException(status_code=400, detail="Unknown clean-up mode")
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        return JSONResponse(preview_cleanup(conn, mode))


@app.post("/api/jobs/cleanup/apply")
async def api_jobs_cleanup_apply(request: Request) -> JSONResponse:
    """JSON clean-up. Requires {"confirm": true} so nothing is deleted by accident."""

    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    mode = str(body.get("mode", "bad"))
    if mode not in CLEANUP_MODES:
        raise HTTPException(status_code=400, detail="Unknown clean-up mode")
    if body.get("confirm") is not True:
        raise HTTPException(status_code=400, detail="Set confirm to true to delete.")
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = apply_cleanup(conn, mode)
    return JSONResponse({"ok": True, "mode": mode, "deleted": res["deleted"]})


@app.post("/api/jobs/delete")
async def api_jobs_delete(request: Request) -> JSONResponse:
    """JSON bulk delete of explicit job lead ids. Requires {"confirm": true}."""
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(body, dict) or not isinstance(body.get("ids", []), list):
        raise HTTPException(status_code=400, detail="Expected a JSON object with an ids list")
    if body.get("confirm") is not True:
        raise HTTPException(status_code=400, detail="Set confirm to true to delete.")
    ids: list[int] = []
    for v in body.get("ids", []):
        try:
            ids.append(int(v))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="ids must be integers") from exc
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        return JSONResponse(delete_job_leads(conn, ids))


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        job = dict(row)
        job["reasons"] = _safe_json_loads(job.get("reasons_json"), [])
        job["red_flags"] = _safe_json_loads(job.get("red_flags_json"), [])
        job["matched_keywords"] = _safe_json_loads(job.get("matched_keywords_json"), [])
        job["missing_keywords"] = _safe_json_loads(job.get("missing_keywords_json"), [])
        packs = [
            {**dict(p), "meta": _safe_json_loads(p["meta_json"], {})}
            for p in conn.execute(
                """
                SELECT * FROM exports_log
                WHERE export_type = 'tailored_pack' AND job_id = ? AND html_path != ''
                ORDER BY id DESC
                """,
                (job_id,),
            ).fetchall()
        ]
        job_drafts = load_job_drafts(conn, job_id)
        tailored = job_tailored_cv(conn, job_id)
        if tailored.get("needs_refresh"):
            job["cv_needs_refresh"] = True
        stored_cv = stored_cv_for_job(conn, job_id, settings.exports_dir)
    return templates.TemplateResponse(
        request,
        "job_detail.html",
        _template_ctx(
            request,
            "jobs",
            job=job,
            packs=packs,
            generated_pack=None,
            job_drafts=job_drafts,
            stored_cv=stored_cv,
            flash_msg=msg,
        ),
    )


@app.post("/jobs/{job_id}/status", response_class=HTMLResponse)
def update_job_user_status(
    request: Request,
    job_id: int,
    user_status: str = Form(...),
) -> Response:
    if user_status not in ("inbox", "shortlisted", "dismissed"):
        raise HTTPException(status_code=400, detail="Invalid status")
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        conn.execute("UPDATE jobs SET user_status = ? WHERE id = ?", (user_status, job_id))
    if request.headers.get("HX-Request"):
        from app.display import plain_user_status

        badge = (
            "badge-emerald"
            if user_status == "shortlisted"
            else ("badge-slate" if user_status == "dismissed" else "badge-sky")
        )
        return HTMLResponse(f"<span class='badge {badge}'>{plain_user_status(user_status)}</span>")
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/jobs/{job_id}/override-duplicate", response_class=HTMLResponse)
def override_job_duplicate(request: Request, job_id: int) -> Response:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        conn.execute(
            "UPDATE jobs SET dedupe_override = 1, dedupe_status = 'new' WHERE id = ?",
            (job_id,),
        )
        score_all_jobs(conn, settings=settings)
    if request.headers.get("HX-Request"):
        return HTMLResponse("<span class='badge badge-emerald'>Marked not a duplicate</span>")
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/jobs/{job_id}/ai-score")
def ai_score_job_route(job_id: int) -> RedirectResponse:
    """Score one job with Gemini after an explicit click. Cached results are reused."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if not settings.gemini_api_key:
            return RedirectResponse(
                f"/jobs/{job_id}?msg="
                + quote_plus("Gemini is not connected. This role stays on the built-in rules."),
                status_code=303,
            )
        result = score_one_job(conn, job_id, settings=settings, use_gemini=True)
    if result.scoring_method == "gemini":
        msg = "AI score saved for this role."
    else:
        msg = "Gemini could not score this role. The built-in rules score is shown."
    return RedirectResponse(f"/jobs/{job_id}?msg=" + quote_plus(msg), status_code=303)


@app.post("/jobs/{job_id}/upload-cv")
async def job_upload_cv(job_id: int, cv_file: UploadFile = File(...)) -> RedirectResponse:
    settings = get_settings()
    data = await cv_file.read()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        result = save_manual_cv_upload(
            conn,
            filename=cv_file.filename or "cv.pdf",
            data=data,
            job_id=job_id,
            settings=settings,
        )
    msg = str(result.get("message") or "Could not save the CV.")
    return RedirectResponse(f"/jobs/{job_id}?msg={quote_plus(msg)}", status_code=303)


@app.post("/jobs/{job_id}/drafts")
def prepare_job_drafts_route(job_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        prepare_job_drafts(conn, job_id, settings=settings)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/jobs/{job_id}/tailored-pack", response_class=HTMLResponse)
def create_tailored_pack_route(
    request: Request,
    job_id: int,
    include_draft_watermark: bool = Form(default=False),
) -> HTMLResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        pack = generate_tailored_pack(
            conn,
            job_id=job_id,
            settings=settings,
            include_draft_watermark=include_draft_watermark,
        )
        job = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        job["reasons"] = _safe_json_loads(job.get("reasons_json"), [])
        job["red_flags"] = _safe_json_loads(job.get("red_flags_json"), [])
        job["matched_keywords"] = _safe_json_loads(job.get("matched_keywords_json"), [])
        job["missing_keywords"] = _safe_json_loads(job.get("missing_keywords_json"), [])
        packs = [
            {**dict(p), "meta": _safe_json_loads(p["meta_json"], {})}
            for p in conn.execute(
                """
                SELECT * FROM exports_log
                WHERE export_type = 'tailored_pack' AND job_id = ? AND html_path != ''
                ORDER BY id DESC
                """,
                (job_id,),
            ).fetchall()
        ]
        job_drafts = load_job_drafts(conn, job_id)
        stored_cv = stored_cv_for_job(conn, job_id, settings.exports_dir)
    generated = pack if pack.get("ok") else None
    flash = "" if pack.get("ok") else str(pack.get("reason") or "Could not prepare this CV.")
    return templates.TemplateResponse(
        request,
        "job_detail.html",
        _template_ctx(
            request,
            "jobs",
            job=job,
            packs=packs,
            generated_pack=generated,
            job_drafts=job_drafts,
            stored_cv=stored_cv,
            flash_msg=flash,
        ),
    )


# ==================== APPLICATIONS ====================


@app.get("/applications", response_class=HTMLResponse)
def applications_list(
    request: Request,
    q: str = Query(default=""),
    outcome: str = Query(default=""),
    role_family: str = Query(default=""),
    source_board: str = Query(default=""),
    msg: str = Query(default=""),
) -> HTMLResponse:
    settings = get_settings()

    clauses: list[str] = []
    params: list[Any] = []
    if outcome:
        clauses.append("a.outcome_category = ?")
        params.append(outcome)
    if role_family:
        clauses.append("a.role_family = ?")
        params.append(role_family)
    if source_board:
        clauses.append("a.source_board = ?")
        params.append(source_board)

    join_sql = ""
    if q.strip():
        fts_q = build_fts_query(q.strip())
        if fts_q:
            join_sql = "JOIN applications_fts f ON f.rowid = a.id"
            clauses.append("applications_fts MATCH ?")
            params.append(fts_q)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with db_read_session(settings.db_path) as conn:
        rows = conn.execute(
            f"SELECT {_APP_LIST_COLUMNS} FROM applications a {join_sql} {where_sql} ORDER BY COALESCE(a.date_applied, '') DESC, a.id DESC LIMIT 400",
            params,
        ).fetchall()
        apps = [dict(r) for r in rows]
        attach_action_flags(conn, apps)
        boards = [
            r["source_board"]
            for r in conn.execute(
                "SELECT DISTINCT source_board FROM applications ORDER BY source_board"
            ).fetchall()
        ]

    return templates.TemplateResponse(
        request,
        "applications.html",
        _template_ctx(
            request,
            "applications",
            applications=apps,
            boards=boards,
            sheet_tabs=[TAB_APPLIED, TAB_IN_PROGRESS, TAB_REJECTED],
            q=q,
            outcome=outcome,
            role_family=role_family,
            source_board=source_board,
            flash_msg=msg,
        ),
    )


@app.post("/applications/{app_id}/queue-writeback")
def queue_application_writeback_route(
    app_id: int,
    kind: str = Form(...),
    status_raw: str = Form(default=""),
    outcome_date: str = Form(default=""),
    target_tab: str = Form(default=""),
) -> RedirectResponse:
    """Queue a local pending Google Sheets write-back row (never contacts Google Sheets)."""
    if kind not in ("status_update", "new_application"):
        raise HTTPException(status_code=400, detail="Invalid write-back kind")
    settings = get_settings()

    with db_session(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id, employer, role, status_raw FROM applications WHERE id = ?",
            (app_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found")

        if kind == "status_update":
            resolved_status = status_raw.strip() or str(row["status_raw"] or "").strip()
            o_date = outcome_date.strip() or None
            t_tab = target_tab.strip() or None
            qid = queue_status_update(
                conn,
                application_id=app_id,
                new_status=resolved_status,
                outcome_date=o_date,
                target_tab=t_tab,
            )
            msg = (
                f"Queued pending Sheets status update (#{qid}) for {row['employer']} - {row['role']}. "
                "Preview and confirm it in Settings."
            )
        else:
            t_tab_new = target_tab.strip() or TAB_APPLIED
            qid = queue_new_application(
                conn,
                application_id=app_id,
                target_tab=t_tab_new,
            )
            msg = (
                f"Queued pending new Sheets row (#{qid}) for {row['employer']} - {row['role']} "
                f"on '{t_tab_new}'. Preview and confirm it in Settings."
            )

    return RedirectResponse(f"/applications?msg={quote_plus(msg)}", status_code=303)


@app.post("/applications/{app_id}/status")
def update_application_status_route(
    app_id: int,
    status_raw: str = Form(...),
    outcome_category: str = Form(default=""),
    outcome_date: str = Form(default=""),
    enqueue_writeback: bool = Form(default=False),
) -> RedirectResponse:
    """Update a tracked application status locally and optionally queue a pending Google Sheets write-back."""
    settings = get_settings()
    from app.db import utc_now_iso
    from app.engine.outcomes import normalise_outcome

    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT id FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found")
        resolved_outcome = outcome_category.strip() or normalise_outcome(status_raw)
        o_date = outcome_date.strip() or None
        conn.execute(
            """
            UPDATE applications
            SET status_raw = ?, outcome_category = ?, outcome_date = COALESCE(?, outcome_date), updated_at = ?
            WHERE id = ?
            """,
            (status_raw.strip(), resolved_outcome, o_date, utc_now_iso(), app_id),
        )
        if enqueue_writeback:
            queue_status_update(
                conn,
                application_id=app_id,
                new_status=status_raw.strip(),
                outcome_date=o_date,
            )
    return RedirectResponse("/applications", status_code=303)


@app.get("/applications/export.csv")
def export_applications_csv_route() -> Response:
    """One-click CSV export of tracked applications in the tracker schema and column order (UTF-8)."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        csv_text = export_applications_csv_text(conn)
    filename = f"applications-export-{date.today().isoformat()}.csv"
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _safe_return_to(value: str, fallback: str) -> str:
    target = (value or "").strip()
    if target.startswith("/") and not target.startswith("//"):
        return target
    return fallback


@app.get("/applications/{app_id}", response_class=HTMLResponse)
def application_detail(
    request: Request,
    app_id: int,
    msg: str = Query(default=""),
    task: str = Query(default=""),
    deadline_date: str = Query(default=""),
    deadline_time: str = Query(default=""),
    link: str = Query(default=""),
) -> HTMLResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found")
        application = dict(row)
        attach_action_flags(conn, [application])
        open_actions = list_family_actions(conn, app_id, ("open", "snoozed"))
        suggested_actions = list_family_actions(conn, app_id, ("suggested",))
        done_actions = list_family_actions(conn, app_id, ("done", "not_needed"))
        emails = [
            dict(r)
            for r in conn.execute(
                """
                SELECT subject, snippet, received_at, created_at, sender
                FROM email_proposals
                WHERE matched_application_id = ?
                ORDER BY id DESC
                """,
                (app_id,),
            ).fetchall()
        ]
        duplicates = likely_duplicate_applications(conn, application)
        matched_job = matched_job_for_application(conn, application)
        interview = interview_details(application, emails)
        timeline = application_timeline(conn, application, emails)
        contact_events = contact_events_for_application(conn, application)
        cv_sent = cv_sent_for_application(conn, matched_job)
        cv_record = application_cv_record(conn, application)
        linked_job_id = matched_job_id_for_application(conn, application)
        stored_cv = stored_cv_for_application(conn, app_id, settings.exports_dir)
    return templates.TemplateResponse(
        request,
        "application_detail.html",
        _template_ctx(
            request,
            "applications",
            application=application,
            open_actions=open_actions,
            suggested_actions=suggested_actions,
            done_actions=done_actions,
            duplicates=duplicates,
            matched_job=matched_job,
            interview=interview,
            timeline=timeline,
            contact_events=contact_events,
            cv_sent=cv_sent,
            cv_record=cv_record,
            stored_cv=stored_cv,
            linked_job_id=linked_job_id,
            emails=emails,
            form_task=request.query_params.get("task", ""),
            form_deadline_date=request.query_params.get("deadline_date", ""),
            form_deadline_time=request.query_params.get("deadline_time", ""),
            form_link=request.query_params.get("link", ""),
            flash_msg=msg,
        ),
    )


@app.post("/applications/{app_id}/details")
def application_save_details(
    app_id: int,
    notes: str = Form(default=""),
    cv_filename: str = Form(default=""),
    return_to: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = save_application_notes_and_cv(conn, app_id, notes=notes, cv_filename=cv_filename)
    dest = _safe_return_to(return_to, f"/applications/{app_id}")
    msg = str(result.get("message") or "Could not save.")
    sep = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{sep}msg={quote_plus(msg)}", status_code=303)


@app.post("/applications/{app_id}/legacy-generic-cv")
def application_set_legacy_generic_cv(
    app_id: int,
    enabled: str = Form(default="1"),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = set_legacy_generic_cv(
            conn, app_id, enabled.strip().lower() not in ("0", "false", "no", "off")
        )
    msg = str(result.get("message") or "Could not save.")
    return RedirectResponse(f"/applications/{app_id}?msg={quote_plus(msg)}", status_code=303)


@app.post("/applications/{app_id}/upload-cv")
async def application_upload_cv(app_id: int, cv_file: UploadFile = File(...)) -> RedirectResponse:
    settings = get_settings()
    data = await cv_file.read()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found")
        result = save_manual_cv_upload(
            conn,
            filename=cv_file.filename or "cv.pdf",
            data=data,
            application_id=app_id,
            job_id=matched_job_id_for_application(conn, row),
            settings=settings,
        )
    msg = str(result.get("message") or "Could not save the CV.")
    return RedirectResponse(f"/applications/{app_id}?msg={quote_plus(msg)}", status_code=303)


@app.post("/applications/{app_id}/link-job")
def application_link_job(
    app_id: int,
    employer: str = Form(default=""),
    role: str = Form(default=""),
    url: str = Form(default=""),
    description: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = create_or_link_job_for_application(
            conn,
            app_id,
            employer=employer,
            role=role,
            url=url,
            description=description,
        )
    if not result.get("ok"):
        return RedirectResponse(
            f"/applications/{app_id}?msg={quote_plus(str(result.get('message') or 'Could not link a job page.'))}",
            status_code=303,
        )
    return RedirectResponse(
        f"/jobs/{int(result['job_id'])}?msg={quote_plus(str(result.get('message') or 'Job page ready.'))}",
        status_code=303,
    )


@app.post("/applications/{app_id}/prepare-cv")
def application_prepare_cv(app_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found")
        job_id = matched_job_id_for_application(conn, row)
        if job_id is None:
            return RedirectResponse(
                f"/applications/{app_id}?msg="
                + quote_plus("Create or link a job page first, then Prepare CV can run."),
                status_code=303,
            )
        pack = generate_tailored_pack(conn, job_id=job_id, settings=settings)
        if pack.get("ok") and pack.get("cv_filename"):
            save_application_notes_and_cv(conn, app_id, cv_filename=str(pack["cv_filename"]))
            msg = "Tailored CV prepared."
        else:
            msg = str(pack.get("reason") or "CV needed.")
    return RedirectResponse(f"/applications/{app_id}?msg={quote_plus(msg)}", status_code=303)


@app.get("/cv-issues", response_class=HTMLResponse)
def cv_issues_page(
    request: Request,
    msg: str = Query(default=""),
    historical: str = Query(default=""),
) -> HTMLResponse:
    settings = get_settings()
    show_historical = historical.strip() in {"1", "true", "yes"}
    with db_read_session(settings.db_path) as conn:
        issues = list_cv_issues(conn, historical=show_historical)
    return templates.TemplateResponse(
        request,
        "cv_issues.html",
        _template_ctx(request, "cv-issues", issues=issues, flash_msg=msg),
    )


def _cv_file_response(stored: dict[str, Any]) -> FileResponse:
    if not stored.get("ok"):
        raise HTTPException(status_code=404, detail="Stored CV not found")
    return FileResponse(
        path=str(stored["path"]),
        filename=str(stored["filename"]),
        media_type=str(stored["content_type"]),
    )


@app.get("/jobs/{job_id}/cv")
def download_job_cv(job_id: int) -> FileResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        stored = stored_cv_for_job(conn, job_id, settings.exports_dir)
    return _cv_file_response(stored)


@app.get("/applications/{app_id}/cv")
def download_application_cv(app_id: int) -> FileResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        stored = stored_cv_for_application(conn, app_id, settings.exports_dir)
    return _cv_file_response(stored)


@app.post("/cv-issues/jobs/{job_id}/prepare")
def cv_issues_prepare_job(job_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        pack = generate_tailored_pack(conn, job_id=job_id, settings=settings)
    msg = "Tailored CV prepared." if pack.get("ok") else str(pack.get("reason") or "CV needed.")
    return RedirectResponse(f"/cv-issues?msg={quote_plus(msg)}", status_code=303)


@app.post("/cv-issues/applications/{app_id}/prepare")
def cv_issues_prepare_application(app_id: int) -> RedirectResponse:
    return application_prepare_cv(app_id)


@app.post("/applications/{app_id}/ai-actions")
def ai_suggest_actions_route(app_id: int) -> RedirectResponse:
    """Ask Gemini for action suggestions for one application after an explicit click."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT id FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found")
        if not settings.gemini_api_key:
            return RedirectResponse(
                f"/applications/{app_id}?msg="
                + quote_plus("Gemini is not connected. Rule-based suggestions are still used."),
                status_code=303,
            )
        created = suggest_gemini_actions_for_application(conn, app_id)
    if created:
        msg = f"Added {created} suggested action(s) for review."
    else:
        msg = "No new AI suggestions for this application."
    return RedirectResponse(f"/applications/{app_id}?msg=" + quote_plus(msg), status_code=303)


@app.post("/applications/{app_id}/actions")
def application_create_action(
    app_id: int,
    task: str = Form(...),
    deadline_date: str = Form(default=""),
    deadline_time: str = Form(default=""),
    link: str = Form(default=""),
    return_to: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    deadline, date_error = deadline_from_form(deadline_date, deadline_time)
    dest = _safe_return_to(return_to, f"/applications/{app_id}")
    if date_error:
        query = urlencode(
            {
                "msg": date_error,
                "task": task,
                "deadline_date": deadline_date,
                "deadline_time": deadline_time,
                "link": link,
            }
        )
        return RedirectResponse(f"{dest}?{query}", status_code=303)
    with db_session(settings.db_path) as conn:
        result = create_action(
            conn,
            app_id,
            task,
            deadline=deadline,
            link=link,
        )
    if not result.get("ok"):
        query = urlencode(
            {
                "msg": str(result.get("message") or "Could not save that action."),
                "task": task,
                "deadline_date": deadline_date,
                "deadline_time": deadline_time,
                "link": link,
            }
        )
        return RedirectResponse(f"{dest}?{query}", status_code=303)
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.post("/actions/add")
def today_create_action(
    application_id: int = Form(...),
    task: str = Form(...),
    deadline_date: str = Form(default=""),
    deadline_time: str = Form(default=""),
    link: str = Form(default=""),
    return_to: str = Form(default="/"),
) -> RedirectResponse:
    settings = get_settings()
    deadline, date_error = deadline_from_form(deadline_date, deadline_time)
    dest = _safe_return_to(return_to, "/")
    kept = {
        "application_id": str(application_id),
        "task": task,
        "deadline_date": deadline_date,
        "deadline_time": deadline_time,
        "link": link,
    }
    if date_error:
        kept["msg"] = date_error
        return RedirectResponse(f"{dest}?{urlencode(kept)}", status_code=303)
    with db_session(settings.db_path) as conn:
        result = create_action(conn, application_id, task, deadline=deadline, link=link)
    if not result.get("ok"):
        kept["msg"] = str(result.get("message") or "Could not save that action.")
        return RedirectResponse(f"{dest}?{urlencode(kept)}", status_code=303)
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.post("/actions/{action_id}/confirm")
def action_confirm(
    action_id: int,
    task: str = Form(default=""),
    deadline_date: str = Form(default=""),
    deadline_time: str = Form(default=""),
    link: str = Form(default=""),
    return_to: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    deadline, date_error = deadline_from_form(deadline_date, deadline_time)
    dest = _safe_return_to(return_to, "/")
    if date_error:
        return RedirectResponse(f"{dest}?msg={quote_plus(date_error)}", status_code=303)
    with db_session(settings.db_path) as conn:
        result = confirm_action(
            conn,
            action_id,
            task=task,
            deadline=deadline,
            link=link,
        )
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.post("/actions/{action_id}/done")
def action_mark_done(action_id: int, return_to: str = Form(default="")) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = mark_action_done(conn, action_id)
    dest = _safe_return_to(return_to, "/")
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.post("/actions/{action_id}/dismiss")
def action_dismiss(action_id: int, return_to: str = Form(default="")) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = dismiss_action(conn, action_id)
    dest = _safe_return_to(return_to, "/")
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.post("/actions/{action_id}/not-needed")
def action_not_needed(action_id: int, return_to: str = Form(default="")) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = mark_action_not_needed(conn, action_id)
    dest = _safe_return_to(return_to, "/")
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.post("/actions/{action_id}/snooze")
def action_snooze(action_id: int, return_to: str = Form(default="")) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = snooze_action(conn, action_id)
    dest = _safe_return_to(return_to, "/")
    return RedirectResponse(
        f"{dest}?msg={quote_plus(str(result.get('message') or 'Saved.'))}", status_code=303
    )


@app.get("/actions/{action_id}/calendar.ics")
def action_calendar(action_id: int) -> Response:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        rows = list_actions(conn, statuses=("open", "snoozed", "suggested", "done"), application_id=None)
        item = next((row for row in rows if int(row["id"]) == action_id), None)
        if item is None:
            raw = conn.execute(
                """
                SELECT aa.*, a.role, a.employer, a.employer_norm, a.role_norm, a.outcome_category
                FROM application_actions aa
                JOIN applications a ON a.id = aa.application_id
                WHERE aa.id = ?
                """,
                (action_id,),
            ).fetchone()
            item = dict(raw) if raw is not None else None
    if item is None:
        raise HTTPException(status_code=404, detail="Action not found")
    ics = action_calendar_ics(item)
    if not ics:
        raise HTTPException(status_code=404, detail="No deadline stored")
    filename = f"action-{action_id}.ics"
    return Response(
        content=ics,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ==================== ANALYTICS ====================


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        report = compute_analytics(conn, settings=settings)
        insights = compute_insights(conn)
        funnel = compute_funnel(
            conn,
            days=request.query_params.get("days", "all"),
            source=request.query_params.get("source", ""),
            category=request.query_params.get("category", ""),
            stall_days=request.query_params.get("stall_days", "14"),
        )
    return templates.TemplateResponse(
        request,
        "analytics.html",
        _template_ctx(request, "analytics", report=report, insights=insights, funnel=funnel, flash_msg=msg),
    )


@app.get("/api/analytics/funnel")
def analytics_funnel_api(
    days: str = Query(default="all"),
    source: str = Query(default=""),
    category: str = Query(default=""),
    stall_days: str = Query(default="14"),
) -> JSONResponse:
    """Structured job-hunt funnel analytics (read-only) with optional filters."""

    settings = get_settings()
    with db_session(settings.db_path) as conn:
        data = compute_funnel(conn, days=days, source=source, category=category, stall_days=stall_days)
    return JSONResponse(data)


@app.post("/analytics/proposals/apply-all")
def apply_all_proposals_route() -> RedirectResponse:
    """Apply every pending scoring suggestion, then dismiss them all (explicit click only)."""
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = apply_all_proposals(conn, settings=settings)
        if res.get("applied"):
            score_all_jobs(conn, settings=settings)
    return RedirectResponse(f"/analytics?msg={quote_plus(str(res.get('message', '')))}", status_code=303)


@app.post("/analytics/proposals/{action}")
def handle_proposal(
    action: str,
    proposal_key: str = Form(...),
) -> RedirectResponse:
    if action not in ("apply", "dismiss"):
        raise HTTPException(status_code=400, detail="Invalid action")
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = apply_or_dismiss_proposal(conn, proposal_key=proposal_key, action=action, settings=settings)
        if action == "apply" and res.get("ok"):
            score_all_jobs(conn, settings=settings)
    return RedirectResponse(f"/analytics?msg={quote_plus(str(res.get('message', '')))}", status_code=303)


# ==================== EMAIL ====================


@app.get("/email", response_class=HTMLResponse)
def email_page(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        proposals = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM email_proposals
                ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC
                LIMIT 100
                """
            ).fetchall()
        ]
    imap_configured = bool(settings.imap_host and settings.imap_user and settings.imap_password)
    g_status = settings.google_credentials_status()
    return templates.TemplateResponse(
        request,
        "email.html",
        _template_ctx(
            request,
            "email",
            proposals=proposals,
            imap_configured=imap_configured,
            gmail_configured=bool(g_status["gmail_ready"]),
            gmail_lookback_days=settings.gmail_lookback_days,
            flash_msg=msg,
        ),
    )


@app.post("/email/upload")
async def email_upload(eml_file: UploadFile = File(...)) -> RedirectResponse:
    raw = await eml_file.read()
    settings = get_settings()
    parsed = parse_eml_bytes(raw)
    with db_session(settings.db_path) as conn:
        res = ingest_parsed_email(conn, parsed, source="eml")
        if res["jobs_added"] > 0:
            dedupe_all_jobs(conn)
            score_all_jobs(conn, settings=settings)
        refresh_action_suggestions(conn)
    msg = f"Parsed .eml ({res['proposal_type']}): {res['extracted_jobs']} alert job(s) extracted."
    return RedirectResponse(f"/email?msg={quote_plus(msg)}", status_code=303)


@app.post("/email/paste")
def email_paste(
    sender: str = Form(default=""),
    subject: str = Form(default=""),
    body_text: str = Form(...),
) -> RedirectResponse:
    settings = get_settings()
    parsed = parse_pasted_email_text(body_text, subject=subject, sender=sender)
    with db_session(settings.db_path) as conn:
        res = ingest_parsed_email(conn, parsed, source="paste")
        if res["jobs_added"] > 0:
            dedupe_all_jobs(conn)
            score_all_jobs(conn, settings=settings)
        refresh_action_suggestions(conn)
    msg = f"Parsed pasted email ({res['proposal_type']}): {res['extracted_jobs']} alert job(s) extracted."
    return RedirectResponse(f"/email?msg={quote_plus(msg)}", status_code=303)


@app.post("/email/imap-fetch")
def email_imap_fetch() -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = fetch_imap_emails_readonly(conn, settings=settings)
        if res.get("jobs_added", 0) > 0:
            dedupe_all_jobs(conn)
            score_all_jobs(conn, settings=settings)
        refresh_action_suggestions(conn)
    return RedirectResponse(f"/email?msg={quote_plus(str(res.get('message', '')))}", status_code=303)


@app.post("/email/gmail-fetch")
def email_gmail_fetch(request: Request) -> Response:
    """Strictly read-only Gmail fetch scanning both read and unread messages."""
    settings = get_settings()
    try:
        with db_session(settings.db_path) as conn:
            res = sync_gmail_messages(conn, settings=settings)
            if res.get("jobs_added", 0) > 0:
                dedupe_all_jobs(conn)
                score_all_jobs(conn, settings=settings)
            refresh_action_suggestions(conn)
    except Exception as exc:
        res = {
            "ok": False,
            "status": "error",
            "scanned": 0,
            "read": 0,
            "unread": 0,
            "new_proposals": 0,
            "duplicates_skipped": 0,
            "message": f"Gmail sync error: {type(exc).__name__}: {exc}",
        }
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 400)
    return RedirectResponse(f"/email?msg={quote_plus(str(res.get('message', '')))}", status_code=303)


@app.post("/email/proposals/{proposal_id}/{action}")
def email_proposal_action(proposal_id: int, action: str) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        if action == "confirm":
            confirm_email_proposal(conn, proposal_id)
            msg = f"Confirmed proposal #{proposal_id}."
        elif action == "dismiss":
            dismiss_email_proposal(conn, proposal_id)
            msg = f"Dismissed proposal #{proposal_id}."
        else:
            raise HTTPException(status_code=400, detail="Invalid action")
    return RedirectResponse(f"/email?msg={msg}", status_code=303)


# ==================== FOLLOW-UPS ====================


@app.get("/followups", response_class=HTMLResponse)
def followups_page(
    request: Request,
    include_completed: bool = Query(default=False),
) -> HTMLResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        buckets = get_followup_buckets(conn, include_completed=include_completed)
    return templates.TemplateResponse(
        request,
        "followups.html",
        _template_ctx(
            request,
            "followups",
            buckets=buckets,
            items=buckets["actionable"],
            include_completed=include_completed,
        ),
    )


@app.post("/followups/{app_id}/done", response_class=HTMLResponse)
def followup_mark_done(request: Request, app_id: int) -> Response:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        mark_application_followed_up(conn, app_id)
    if request.headers.get("HX-Request"):
        return HTMLResponse("<span class='badge badge-emerald'>Marked followed up</span>")
    return RedirectResponse("/followups", status_code=303)


@app.post("/followups/{app_id}/archive")
def followup_archive(app_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        archive_stale_followup(conn, app_id)
    return RedirectResponse("/followups", status_code=303)


# ==================== EXPORTS ====================


@app.get("/exports", response_class=HTMLResponse)
def exports_page(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    default_since = (date.today() - timedelta(days=7)).isoformat()
    default_until = date.today().isoformat()
    with db_session(settings.db_path) as conn:
        exports = [
            {**dict(r), "meta": _safe_json_loads(r["meta_json"], {})}
            for r in conn.execute("SELECT * FROM exports_log ORDER BY id DESC LIMIT 40").fetchall()
        ]
    return templates.TemplateResponse(
        request,
        "exports.html",
        _template_ctx(
            request,
            "exports",
            exports=exports,
            jobcentre_latest=next((e for e in exports if e["export_type"] == "jobcentre_review"), None),
            default_since=default_since,
            default_until=default_until,
            flash_msg=msg,
        ),
    )


@app.post("/exports/jobcentre")
def create_jobcentre_export(
    since_date: str = Form(...),
    until_date: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        res = generate_jobcentre_report(
            conn,
            since_date=since_date,
            until_date=until_date.strip() or None,
            settings=settings,
        )
    status = "PDF ready" if res["pdf_ok"] else res["pdf_message"]
    msg = f"Jobcentre report generated ({res['summary']['applications_submitted']} applications). {status}"
    return RedirectResponse(f"/exports?msg={msg}", status_code=303)


@app.get("/exports/file/{export_id}/{kind}")
def download_export_file(export_id: int, kind: str) -> FileResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM exports_log WHERE id = ?", (export_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Export not found")
    meta = _safe_json_loads(row["meta_json"], {})
    path_map = {
        "html": row["html_path"],
        "pdf": row["pdf_path"],
        "suitability": meta.get("suitability_path", ""),
        "prep": meta.get("prep_path", ""),
        "gap": meta.get("gap_path", ""),
        "markdown": meta.get("markdown_path", ""),
        "csv": meta.get("csv_path", ""),
    }
    target = path_map.get(kind, "")
    if not target:
        raise HTTPException(status_code=404, detail="Requested file not available for this export")
    p = Path(target).resolve()
    exports_root = settings.exports_dir.resolve()
    if not str(p).startswith(str(exports_root)) or not p.exists():
        raise HTTPException(status_code=404, detail="Export file missing")
    return FileResponse(path=str(p), filename=p.name)


# ==================== NEEDS YOU, QUEUE, MORE ====================


@app.get("/needs", response_class=HTMLResponse)
def needs_page(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        questions = list_open_questions(conn)
        paused = list_queue(conn, status="paused")
        buckets = get_followup_buckets(conn)
        proposals = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM email_proposals
                WHERE status = 'pending'
                ORDER BY id DESC
                LIMIT 30
                """
            ).fetchall()
        ]
        interviews = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT {_APP_LIST_COLUMNS}
                FROM applications a
                WHERE a.outcome_category IN ('interview', 'in_progress', 'offer')
                ORDER BY a.id DESC
                LIMIT 20
                """
            ).fetchall()
        ]
        attach_action_flags(conn, interviews)
    return templates.TemplateResponse(
        request,
        "needs.html",
        _template_ctx(
            request,
            "needs",
            questions=questions,
            paused=paused,
            followups=buckets["actionable"],
            followup_count=len(buckets["actionable"]),
            proposals=proposals,
            interviews=interviews,
            flash_msg=msg,
        ),
    )


@app.post("/needs/questions/{question_id}")
def needs_answer_question(question_id: int, answer_text: str = Form(...)) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        result = answer_open_question(conn, question_id, answer_text, settings=settings)
        if result.get("ok"):
            process_apply_queue(conn, settings=settings)
    msg = "Answer saved. Future applications can use it." if result.get("ok") else str(result.get("message"))
    return RedirectResponse(f"/needs?msg={quote_plus(msg)}", status_code=303)


@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    with db_read_session(settings.db_path) as conn:
        items = list_queue(conn)
    return templates.TemplateResponse(
        request,
        "queue.html",
        _template_ctx(
            request,
            "today",
            items=items,
            submission=submission_gate(settings),
            flash_msg=msg,
        ),
    )


@app.post("/queue/prepare")
def queue_prepare() -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        process_apply_queue(conn, settings=settings)
    return RedirectResponse(
        "/queue?msg=" + quote_plus("CVs prepared. Applications are not sent automatically."), status_code=303
    )


@app.post("/jobs/{job_id}/contacted")
def job_mark_contacted(job_id: int) -> RedirectResponse:
    settings = get_settings()
    with db_session(settings.db_path) as conn:
        mark_manual_contact(conn, job_id)
    return RedirectResponse(
        "/needs?msg=" + quote_plus("Marked as contacted. Automation on this role is paused."), status_code=303
    )


@app.get("/more", response_class=HTMLResponse)
def more_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "more.html", _template_ctx(request, "more"))


# ==================== SETTINGS ====================


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    watchlist = load_watchlist(settings)
    scoring = load_scoring(settings)
    prefilter = watchlist.get("title_prefilter") if isinstance(watchlist.get("title_prefilter"), dict) else {}
    include_keywords = [str(k).strip() for k in (prefilter.get("include_keywords") or []) if str(k).strip()]
    exclude_keywords = [str(k).strip() for k in (prefilter.get("exclude_keywords") or []) if str(k).strip()]
    thresholds = scoring.get("thresholds") if isinstance(scoring.get("thresholds"), dict) else {}
    answers = load_known_answers(settings)["answers"]
    with db_session(settings.db_path) as conn:
        sheets_status = get_latest_sheets_status(conn, settings=settings)
        if not settings.google_sheets_allow_writeback:
            sheets_status["writeback_queue"] = []
        recent_runs = [
            dict(r) for r in conn.execute("SELECT * FROM collector_runs ORDER BY id DESC LIMIT 12").fetchall()
        ]
        last_search = _last_search_status(conn)
        last_pipeline = conn.execute("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 1").fetchone()
        gemini_usage_today = get_daily_usage(conn)
    return templates.TemplateResponse(
        request,
        "settings.html",
        _template_ctx(
            request,
            "more",
            watchlist=watchlist,
            include_keywords="\n".join(include_keywords),
            exclude_keywords="\n".join(exclude_keywords),
            scoring_base=scoring.get("base_score", 40),
            scoring_strong=thresholds.get("strong_fit", 75),
            scoring_good=thresholds.get("good_fit", 60),
            scoring_review=thresholds.get("review", 45),
            integrations=settings.integration_status(),
            scheduler_enabled=settings.scheduler_enabled,
            scheduler_hours=settings.scheduler_hours,
            scheduler_timezone=settings.scheduler_timezone,
            answers=answers,
            sheets_status=sheets_status,
            recent_runs=recent_runs,
            last_pipeline=dict(last_pipeline) if last_pipeline else None,
            last_search=last_search,
            submission=submission_gate(settings),
            gemini_usage_today=gemini_usage_today,
            gemini_daily_budget=settings.gemini_daily_budget,
            gemini_auto_score=settings.gemini_auto_score,
            gemini_max_calls_per_minute=settings.gemini_max_calls_per_minute,
            flash_msg=msg,
        ),
    )


@app.post("/settings/watchlist/add")
def settings_add_board(
    provider: str = Form(...),
    token: str = Form(...),
    label: str = Form(...),
    uk_only: bool = Form(default=True),
) -> RedirectResponse:
    settings = get_settings()
    wl = load_watchlist(settings)
    boards = list(wl.get("boards", []))
    boards.append(
        {
            "provider": provider.strip().lower(),
            "token": token.strip(),
            "label": label.strip() or token.strip(),
            "uk_only": bool(uk_only),
            "enabled": True,
        }
    )
    wl["boards"] = boards
    save_yaml_file(settings.watchlist_path, wl)
    return RedirectResponse("/settings?msg=Company board added.", status_code=303)


@app.post("/settings/watchlist/keywords")
def settings_save_watchlist_keywords(
    include_keywords: str = Form(default=""),
    exclude_keywords: str = Form(default=""),
) -> RedirectResponse:
    settings = get_settings()
    wl = load_watchlist(settings)
    prefilter = dict(wl.get("title_prefilter") or {})
    prefilter["include_keywords"] = [line.strip() for line in include_keywords.splitlines() if line.strip()]
    prefilter["exclude_keywords"] = [line.strip() for line in exclude_keywords.splitlines() if line.strip()]
    wl["title_prefilter"] = prefilter
    save_yaml_file(settings.watchlist_path, wl)
    return RedirectResponse("/settings?msg=Job search words saved.", status_code=303)


@app.post("/settings/answers")
def settings_save_answer(answer_key: str = Form(...), answer_value: str = Form(...)) -> RedirectResponse:
    from app.engine.context import save_known_answer

    settings = get_settings()
    save_known_answer(answer_key, answer_value, settings=settings)
    return RedirectResponse("/settings?msg=Known answer saved.", status_code=303)


@app.post("/settings/scoring/plain")
def settings_save_scoring_plain(
    base_score: int = Form(...),
    strong_fit: int = Form(...),
    good_fit: int = Form(...),
    review: int = Form(...),
) -> RedirectResponse:
    settings = get_settings()
    scoring = load_scoring(settings)
    scoring["base_score"] = int(base_score)
    thresholds = dict(scoring.get("thresholds") or {})
    thresholds["strong_fit"] = int(strong_fit)
    thresholds["good_fit"] = int(good_fit)
    thresholds["review"] = int(review)
    scoring["thresholds"] = thresholds
    save_yaml_file(settings.scoring_path, scoring)
    with db_session(settings.db_path) as conn:
        score_all_jobs(conn, settings=settings)
    return RedirectResponse("/settings?msg=Fit scoring saved and jobs scored again.", status_code=303)


# ==================== v3.0 ROUTES ====================

app.include_router(v3_router)
register_jobcentre_v3(app)
