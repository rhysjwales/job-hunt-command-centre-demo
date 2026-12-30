"""APScheduler weekday background polling (GET-only collection, scoring, queue preparation)."""

from __future__ import annotations

import logging
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.collectors.email_parser import fetch_imap_emails_readonly
from app.config import Settings, get_settings
from app.db import db_session, init_db
from app.engine.actions import refresh_action_suggestions
from app.engine.dedupe import dedupe_all_jobs
from app.engine.pipeline import run_collection_pipeline
from app.engine.scorer import score_all_jobs
from app.integrations.gmail_api import sync_gmail_messages
from app.integrations.sheets_tracker import sync_google_sheet

logger = logging.getLogger("jobhunt.scheduler")


def run_scheduled_sheets_sync(settings: Settings | None = None) -> dict[str, Any]:
    """Scheduled read-only Google Sheets pull. Never performs write-back."""
    s = settings or get_settings()
    init_db(s)
    try:
        with db_session(s.db_path) as conn:
            res = sync_google_sheet(conn, settings=s)
            if res.get("ok"):
                dedupe_all_jobs(conn)
                score_all_jobs(conn, settings=s)
                refresh_action_suggestions(conn)
    except Exception as exc:
        res = {"ok": False, "status": "error", "message": f"Scheduled tracker read skipped: {exc}"}
        logger.info("Scheduled Google Sheets read-only pull failed without stopping the job search: %s", exc)
        return res
    logger.info("Scheduled Google Sheets read-only pull: %s", res.get("message"))
    return res


def run_scheduled_gmail_sync(settings: Settings | None = None) -> dict[str, Any]:
    """Scheduled read-only mail check. Skips any mailbox that is not already connected."""
    s = settings or get_settings()
    init_db(s)
    gmail_ready = bool(s.google_credentials_status().get("gmail_ready"))
    imap_ready = bool(s.imap_host and s.imap_user and s.imap_password)
    if not gmail_ready and not imap_ready:
        res = {"ok": True, "status": "skipped", "message": "No mailbox is connected."}
        logger.info("Scheduled mail read skipped: no mailbox is connected.")
        return res
    messages: list[str] = []
    try:
        with db_session(s.db_path) as conn:
            if gmail_ready:
                gmail_res = sync_gmail_messages(conn, settings=s)
                messages.append(str(gmail_res.get("message") or "Gmail checked."))
                if gmail_res.get("jobs_added", 0) > 0:
                    dedupe_all_jobs(conn)
                    score_all_jobs(conn, settings=s)
            else:
                messages.append("Gmail is not connected.")
            if imap_ready:
                imap_res = fetch_imap_emails_readonly(conn, settings=s)
                messages.append(str(imap_res.get("message") or "Mailbox checked."))
                if imap_res.get("jobs_added", 0) > 0:
                    dedupe_all_jobs(conn)
                    score_all_jobs(conn, settings=s)
            refresh_action_suggestions(conn)
    except Exception as exc:
        res = {"ok": False, "status": "error", "message": f"Scheduled mail read skipped: {exc}"}
        logger.info("Scheduled mail read failed without stopping the job search: %s", exc)
        return res
    res = {"ok": True, "status": "ok", "message": " ".join(messages)}
    logger.info("Scheduled mail read: %s", res.get("message"))
    return res


def run_scheduled_pipeline(settings: Settings | None = None) -> dict[str, Any]:
    """Run GET-only collectors and later stages with independent commits per stage."""
    return run_collection_pipeline(
        settings,
        trigger="scheduled",
        resolve_limit=100,
        resolve_delay=0.2,
        liveness_limit=60,
        liveness_delay=0.25,
        skip_liveness=True,
        include_ats_boards=True,
        include_apply_queue=True,
    )


def run_scheduled_weekday(settings: Settings | None = None) -> dict[str, Any]:
    """Run the weekday search, tracker read and mail check one after another."""
    s = settings or get_settings()
    results: dict[str, Any] = {}
    results["pipeline"] = run_scheduled_pipeline(s)
    if s.sheets_sync_scheduled:
        results["sheets"] = run_scheduled_sheets_sync(s)
    if s.gmail_sync_scheduled:
        results["gmail"] = run_scheduled_gmail_sync(s)
    return results


def build_scheduler(settings: Settings | None = None) -> BackgroundScheduler:
    """Create a configured weekday BackgroundScheduler (default 08:15 and 13:15 Europe/London)."""
    s = settings or get_settings()
    sched = BackgroundScheduler(timezone=s.scheduler_timezone)

    slots = [part.strip() for part in s.scheduler_hours.split(",") if part.strip()]
    if not slots:
        slots = ["8:15", "13:15"]

    for idx, slot in enumerate(slots):
        try:
            hh_str, mm_str = slot.split(":", 1)
            hour, minute = int(hh_str), int(mm_str)
        except ValueError:
            continue
        trigger = CronTrigger(
            day_of_week="mon-fri",
            hour=hour,
            minute=minute,
            timezone=s.scheduler_timezone,
        )
        sched.add_job(
            run_scheduled_weekday,
            trigger=trigger,
            kwargs={"settings": s},
            id=f"weekday_poll_{idx}_{hour:02d}_{minute:02d}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    return sched
