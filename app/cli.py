"""Command-line interface: python -m app.cli import | collect | score | liveness | analytics | jobcentre | export-csv | tailored-pack | sheets-sync | sheets-writeback | gmail-sync | google-auth | serve."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import uvicorn

from app.config import get_settings
from app.db import db_session, init_db
from app.engine.apply_queue import process_apply_queue
from app.engine.dedupe import dedupe_all_jobs
from app.engine.importer import import_all_seed_data
from app.engine.learner import compute_analytics
from app.engine.liveness import check_jobs_liveness
from app.engine.pipeline import run_collection_pipeline
from app.engine.scorer import score_all_jobs
from app.exports.csv_export import write_applications_csv
from app.exports.cv_pack import generate_tailored_pack
from app.exports.jobcentre import generate_jobcentre_report
from app.integrations.gmail_api import sync_gmail_messages
from app.integrations.google_auth import run_installed_app_oauth_flow
from app.integrations.sheets_tracker import (
    TAB_APPLIED,
    approve_and_apply_writeback,
    cancel_writeback,
    list_writeback_queue,
    preview_writeback,
    queue_new_application,
    queue_status_update,
    sync_google_sheet,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Job-Hunt Command Centre CLI (draft and export only, read-only GET collectors).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("import", help="Import applications CSV and seed Google Sheet tabs idempotently.")

    p_collect = sub.add_parser(
        "collect",
        help="Run public ATS collectors (HTTP GET only), resolve URLs, dedupe, check liveness, score, and prepare the application queue.",
    )
    sub.add_parser(
        "apply-queue",
        help="Prepare CVs and application queue items. Submission stays off unless reviewed and enabled.",
    )
    p_collect.add_argument(
        "--skip-liveness", action="store_true", help="Skip polite liveness check after collecting."
    )
    p_collect.add_argument(
        "--liveness-limit",
        type=int,
        default=150,
        help="Max unchecked jobs to check for liveness after collecting.",
    )
    p_collect.add_argument(
        "--liveness-delay", type=float, default=0.2, help="Polite delay in seconds between liveness requests."
    )

    sub.add_parser("score", help="Run deduplication and deterministic fit/red-flag scoring.")

    p_live = sub.add_parser("liveness", help="Check HTTP liveness for collected jobs.")
    p_live.add_argument("--limit", type=int, default=150, help="Max jobs to check in this run.")
    p_live.add_argument("--delay", type=float, default=0.2, help="Polite delay in seconds between requests.")
    p_live.add_argument("--only-unchecked", action="store_true", help="Only check jobs never checked yet.")

    sub.add_parser("analytics", help="Compute feedback analytics and learning proposals.")

    p_jc = sub.add_parser("jobcentre", help="Generate Jobcentre Work Search Review HTML and PDF.")
    p_jc.add_argument("--since", required=True, help="Start date YYYY-MM-DD (last appointment).")
    p_jc.add_argument("--until", default=None, help="Optional end date YYYY-MM-DD (default today).")

    p_csv = sub.add_parser("export-csv", help="Export tracked applications to CSV in the tracker schema.")
    p_csv.add_argument(
        "--output",
        default=None,
        help="Optional output file path (default data/exports/applications-export-YYYY-MM-DD.csv).",
    )

    p_pack = sub.add_parser(
        "tailored-pack",
        help="Generate a Tailored Application Pack (CV HTML/PDF, gap report, suitability, prep).",
    )
    p_pack.add_argument(
        "--job-id",
        type=int,
        action="append",
        default=None,
        help="Database ID of the collected job. Repeat for a batch.",
    )
    p_pack.add_argument(
        "--shortlisted",
        action="store_true",
        help="Prepare CVs for kanban-shortlisted jobs that are not in the apply queue.",
    )
    p_pack.add_argument(
        "--draft-watermark",
        action="store_true",
        help="Include optional DRAFT watermark on the CV PDF/HTML (default off).",
    )

    p_repair = sub.add_parser(
        "repair-linkedin-alerts",
        help="Repair LinkedIn alert employer and location fields. Dry run unless --apply is set.",
    )
    p_repair.add_argument(
        "--apply",
        action="store_true",
        help="Write the repaired company, location and score. Default is a dry run.",
    )

    sub.add_parser("sheets-sync", help="Read-only pull from the Google Sheets tracker into SQLite.")

    p_wb = sub.add_parser("sheets-writeback", help="Manage the staged Google Sheets write-back queue.")
    wb_sub = p_wb.add_subparsers(dest="wb_action", required=True)
    p_wb_list = wb_sub.add_parser("list", help="List staged write-back queue items.")
    p_wb_list.add_argument(
        "--status", default=None, help="Optional status filter (pending, applied, cancelled, failed)."
    )
    p_wb_queue = wb_sub.add_parser(
        "queue", help="Stage a local pending write-back item (never contacts Google Sheets)."
    )
    p_wb_queue.add_argument(
        "--application-id", type=int, required=True, help="Local database ID of the application."
    )
    p_wb_queue.add_argument(
        "--kind",
        choices=("status_update", "new_application"),
        required=True,
        help="Write-back kind (status_update or new_application).",
    )
    p_wb_queue.add_argument(
        "--status",
        default=None,
        help="Proposed status text for status_update (defaults to current status_raw).",
    )
    p_wb_queue.add_argument(
        "--outcome-date", default=None, help="Optional outcome date YYYY-MM-DD for status_update."
    )
    p_wb_queue.add_argument("--target-tab", default=None, help="Optional target Google Sheet tab name.")
    p_wb_prev = wb_sub.add_parser(
        "preview", help="Dry-run diff preview against Google Sheets (strictly read-only)."
    )
    p_wb_prev.add_argument("queue_id", type=int, help="Write-back queue item ID.")
    p_wb_apply = wb_sub.add_parser(
        "apply",
        help="Explicitly apply a previewed write-back (requires --confirm and GOOGLE_SHEETS_ALLOW_WRITEBACK=true).",
    )
    p_wb_apply.add_argument("queue_id", type=int, help="Write-back queue item ID.")
    p_wb_apply.add_argument(
        "--confirm",
        action="store_true",
        help="Explicitly confirm writing this staged change to Google Sheets.",
    )
    p_wb_cancel = wb_sub.add_parser("cancel", help="Cancel a staged write-back item locally.")
    p_wb_cancel.add_argument("queue_id", type=int, help="Write-back queue item ID.")

    sub.add_parser("gmail-sync", help="Read-only Gmail API sync scanning both read and unread messages.")

    p_gauth = sub.add_parser(
        "google-auth", help="One-time OAuth2 installed-app authorisation helper for Google Sheets and Gmail."
    )
    p_gauth.add_argument(
        "--services",
        default="sheets,gmail",
        help="Comma-separated services to authorise (default: sheets,gmail).",
    )
    p_gauth.add_argument(
        "--no-browser",
        action="store_true",
        help="Print authorisation URL for headless home servers instead of opening a local browser.",
    )

    p_serve = sub.add_parser("serve", help="Run the local FastAPI dashboard server.")
    p_serve.add_argument("--host", default=None, help="Bind host (default from .env / 127.0.0.1).")
    p_serve.add_argument("--port", type=int, default=None, help="Bind port (default from .env / 8080).")

    args = parser.parse_args(argv)
    settings = get_settings()
    init_db(settings)

    if args.command == "import":
        with db_session(settings.db_path) as conn:
            summary = import_all_seed_data(conn, settings=settings)
            from app.engine.actions import refresh_action_suggestions

            refresh_action_suggestions(conn)
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "collect":
        result = run_collection_pipeline(
            settings,
            trigger="cli",
            resolve_limit=150,
            resolve_delay=0.15,
            liveness_limit=args.liveness_limit,
            liveness_delay=args.liveness_delay,
            skip_liveness=bool(args.skip_liveness),
            include_ats_boards=True,
            include_apply_queue=True,
        )
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("status") in ("ok", "partial") else 1

    if args.command == "apply-queue":
        with db_session(settings.db_path) as conn:
            result = process_apply_queue(conn, settings=settings)
        print(json.dumps(result, indent=2, default=str))
        return 0

    if args.command == "score":
        with db_session(settings.db_path) as conn:
            dedupe_res = dedupe_all_jobs(conn)
            score_res = score_all_jobs(conn, settings=settings)
        print(json.dumps({"dedupe": dedupe_res, "score": score_res}, indent=2))
        return 0

    if args.command == "liveness":
        with db_session(settings.db_path) as conn:
            live_res = check_jobs_liveness(
                conn,
                limit=args.limit,
                delay_seconds=args.delay,
                only_unchecked=args.only_unchecked,
            )
            score_res = score_all_jobs(conn, settings=settings)
        print(json.dumps({"liveness": live_res, "score": score_res}, indent=2))
        return 0

    if args.command == "analytics":
        with db_session(settings.db_path) as conn:
            report = compute_analytics(conn, settings=settings)
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "jobcentre":
        until = args.until or date.today().isoformat()
        with db_session(settings.db_path) as conn:
            res = generate_jobcentre_report(conn, since_date=args.since, until_date=until, settings=settings)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "export-csv":
        out_path = Path(args.output) if args.output else None
        with db_session(settings.db_path) as conn:
            res = write_applications_csv(conn, output_path=out_path, settings=settings)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "tailored-pack":
        if not args.job_id and not args.shortlisted:
            print("Give --job-id or --shortlisted.")
            return 2
        with db_session(settings.db_path) as conn:
            job_ids: list[int] = []
            if args.job_id:
                job_ids.extend(int(job_id) for job_id in args.job_id)
            if args.shortlisted:
                rows = conn.execute(
                    """
                    SELECT j.id
                    FROM jobs j
                    WHERE (j.kanban_stage = 'shortlist' OR j.user_status = 'shortlisted')
                      AND j.id NOT IN (
                        SELECT job_id FROM apply_queue
                        WHERE status IN ('queued', 'prepared', 'paused', 'ready', 'needs_review')
                      )
                    ORDER BY j.id
                    """
                ).fetchall()
                job_ids.extend(int(row["id"]) for row in rows if int(row["id"]) not in job_ids)
            results: list[dict] = []
            deferred: list[int] = []
            quota_hit = False
            batch = len(job_ids) > 1 or bool(args.shortlisted)

            def _quota_reason(result: dict) -> bool:
                text = f"{result.get('reason', '')} {' '.join(result.get('gemini_fallback_reasons') or [])}".lower()
                return "daily limit" in text or "daily quota" in text or "gemini limit" in text

            def _busy_result(result: dict) -> bool:
                text = f"{result.get('reason', '')} {' '.join(result.get('gemini_fallback_reasons') or [])}".lower()
                return (not result.get("ok")) and (
                    "gemini busy" in text or "503" in text or "high demand" in text
                )

            for job_id in job_ids:
                if quota_hit:
                    from app.engine.cv_guard import mark_job_cv_needed

                    reason = "Could not prepare this CV. Gemini limit."
                    mark_job_cv_needed(conn, job_id, reason)
                    results.append({"ok": False, "job_id": job_id, "reason": reason, "cv_needed": True})
                    continue
                result = generate_tailored_pack(
                    conn,
                    job_id=job_id,
                    settings=settings,
                    include_draft_watermark=bool(args.draft_watermark),
                )
                result["job_id"] = job_id
                if batch and _busy_result(result):
                    deferred.append(job_id)
                    continue
                results.append(result)
                if _quota_reason(result):
                    quota_hit = True
            for job_id in deferred:
                if quota_hit:
                    from app.engine.cv_guard import mark_job_cv_needed

                    reason = "Could not prepare this CV. Gemini limit."
                    mark_job_cv_needed(conn, job_id, reason)
                    results.append({"ok": False, "job_id": job_id, "reason": reason, "cv_needed": True})
                    continue
                result = generate_tailored_pack(
                    conn,
                    job_id=job_id,
                    settings=settings,
                    include_draft_watermark=bool(args.draft_watermark),
                )
                result["job_id"] = job_id
                results.append(result)
                if _quota_reason(result):
                    quota_hit = True
        print(
            json.dumps(
                results[0] if len(results) == 1 and args.job_id and not args.shortlisted else results,
                indent=2,
            )
        )
        return 0

    if args.command == "repair-linkedin-alerts":
        from app.collectors.email_parser import repair_linkedin_alert_jobs

        with db_session(settings.db_path) as conn:
            res = repair_linkedin_alert_jobs(conn, apply=bool(args.apply), settings=settings)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "sheets-sync":
        with db_session(settings.db_path) as conn:
            res = sync_google_sheet(conn, settings=settings)
            if res.get("ok"):
                dedupe_all_jobs(conn)
                score_all_jobs(conn, settings=settings)
                from app.engine.actions import refresh_action_suggestions

                refresh_action_suggestions(conn)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "sheets-writeback":
        with db_session(settings.db_path) as conn:
            if args.wb_action == "list":
                items = list_writeback_queue(conn, status=args.status)
                print(json.dumps(items, indent=2))
                return 0
            if args.wb_action == "queue":
                app_row = conn.execute(
                    "SELECT id, status_raw FROM applications WHERE id = ?",
                    (args.application_id,),
                ).fetchone()
                if app_row is None:
                    print(
                        json.dumps(
                            {"ok": False, "message": f"Application {args.application_id} not found."},
                            indent=2,
                        )
                    )
                    return 1
                if args.kind == "status_update":
                    status_text = (args.status or "").strip() or str(app_row["status_raw"] or "").strip()
                    qid = queue_status_update(
                        conn,
                        application_id=args.application_id,
                        new_status=status_text,
                        outcome_date=args.outcome_date,
                        target_tab=args.target_tab,
                    )
                else:
                    target_tab = (args.target_tab or "").strip() or TAB_APPLIED
                    qid = queue_new_application(
                        conn,
                        application_id=args.application_id,
                        target_tab=target_tab,
                    )
                queued = conn.execute(
                    "SELECT id, kind, application_id, target_tab, status FROM sheet_writeback_queue WHERE id = ?",
                    (qid,),
                ).fetchone()
                out = {
                    "ok": True,
                    "queue_id": qid,
                    "kind": str(queued["kind"]) if queued is not None else args.kind,
                    "application_id": args.application_id,
                    "target_tab": str(queued["target_tab"]) if queued is not None else "",
                    "status": str(queued["status"]) if queued is not None else "pending",
                }
                print(json.dumps(out, indent=2))
                return 0
            if args.wb_action == "preview":
                res = preview_writeback(conn, queue_id=args.queue_id, settings=settings)
                print(json.dumps(res, indent=2))
                return 0 if res.get("ok") else 1
            if args.wb_action == "apply":
                res = approve_and_apply_writeback(
                    conn,
                    queue_id=args.queue_id,
                    confirm=bool(args.confirm),
                    settings=settings,
                )
                print(json.dumps(res, indent=2))
                return 0 if res.get("ok") else 1
            if args.wb_action == "cancel":
                res = cancel_writeback(conn, queue_id=args.queue_id)
                print(json.dumps(res, indent=2))
                return 0 if res.get("ok") else 1
        return 1

    if args.command == "gmail-sync":
        with db_session(settings.db_path) as conn:
            res = sync_gmail_messages(conn, settings=settings)
            if res.get("jobs_added", 0) > 0:
                dedupe_all_jobs(conn)
                score_all_jobs(conn, settings=settings)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "google-auth":
        services = [part.strip() for part in str(args.services).split(",") if part.strip()]
        res = run_installed_app_oauth_flow(
            services=services,
            settings=settings,
            no_browser=bool(args.no_browser),
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "serve":
        host = args.host or settings.host
        port = args.port or settings.port
        uvicorn.run("app.main:app", host=host, port=port, reload=False, timeout_keep_alive=120)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
