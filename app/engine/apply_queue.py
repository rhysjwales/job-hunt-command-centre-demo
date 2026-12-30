"""Application queue: find strong jobs, build CVs, pause on unknowns or contact, submit only when reviewed."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.db import utc_now_iso
from app.engine.contact import contact_for_job, record_contact_event
from app.engine.context import load_known_answers
from app.engine.cv_guard import (
    is_generic_cv_filename,
    job_ready_for_apply,
    job_tailored_cv,
    mark_job_cv_needed,
)
from app.engine.fit_rules import cv_library_blocker, parked_or_blocked_reason, passes_fit_rules
from app.engine.normalize import classify_apply_path, normalise_company
from app.engine.screening import evaluate_screening
from app.engine.submit import build_application_payload, submission_gate, submit_application
from app.exports.cv_pack import generate_tailored_pack

QUEUE_OPEN_STATUSES = ("queued", "prepared", "paused", "ready", "needs_review")
QUEUE_STALE_CLOSE_STATUSES = (
    "queued",
    "prepared",
    "paused",
    "ready",
    "needs_review",
    "awaiting_confirmation",
    "failed",
)
# A queued role stays on Ready to apply only while Alex is still applying for it.
ACTIVE_QUEUE_JOB_SQL = """
    j.user_status != 'dismissed'
    AND COALESCE(j.kanban_stage, '') NOT IN ('not_applying', 'rejected', 'applied', 'in_progress', 'offer', 'hidden')
    AND j.liveness_status != 'closed'
    AND NOT EXISTS (
        SELECT 1 FROM applications a
        WHERE (
            j.company_norm != '' AND j.title_norm != ''
            AND a.employer_norm = j.company_norm
            AND a.role_norm = j.title_norm
        )
        OR (
            a.canonical_url != ''
            AND a.canonical_url IN (j.canonical_url, j.url, COALESCE(j.resolved_url, ''))
        )
    )
    AND NOT EXISTS (
        SELECT 1 FROM tracker_items t
        WHERE t.list_type = 'not_applying'
          AND (
            (
                j.company_norm != '' AND j.title_norm != ''
                AND t.employer_norm = j.company_norm
                AND t.role_norm = j.title_norm
            )
            OR (
                t.canonical_url != ''
                AND t.canonical_url IN (j.canonical_url, j.url, COALESCE(j.resolved_url, ''))
            )
          )
    )
"""


def _job_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return dict(row)


def enqueue_best_jobs(conn: sqlite3.Connection, settings: Settings | None = None) -> dict[str, int]:
    s = settings or get_settings()
    rows = conn.execute(
        f"""
        SELECT * FROM jobs j
        WHERE (j.dedupe_status = 'new' OR j.dedupe_override = 1)
          AND j.recommendation IN ('Strong fit', 'Good fit')
          AND j.fit_score >= ?
          AND {ACTIVE_QUEUE_JOB_SQL}
        ORDER BY j.fit_score DESC, j.id DESC
        """,
        (s.auto_apply_min_score,),
    ).fetchall()
    inserted = 0
    now = utc_now_iso()
    for row in rows:
        job = dict(row)
        ok, _reason = passes_fit_rules(job)
        if not ok:
            continue
        existing = conn.execute("SELECT id FROM apply_queue WHERE job_id = ?", (row["id"],)).fetchone()
        if existing:
            continue
        conn.execute(
            """
            INSERT INTO apply_queue (job_id, status, stage, next_action, created_at, updated_at)
            VALUES (?, 'queued', 'queued', 'Prepare the matching CV', ?, ?)
            """,
            (row["id"], now, now),
        )
        inserted += 1
    return {"queued_new": inserted, "candidates": len(rows)}


def _update_queue_item(conn: sqlite3.Connection, queue_id: int, **fields: Any) -> None:
    fields["updated_at"] = utc_now_iso()
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn.execute(
        f"UPDATE apply_queue SET {assignments} WHERE id = ?",
        [*fields.values(), queue_id],
    )


def prepare_queue_item(
    conn: sqlite3.Connection,
    item: dict[str, Any],
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    fetch_remote_questions: bool = False,
) -> dict[str, Any]:
    s = settings or get_settings()
    job_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (item["job_id"],)).fetchone()
    if job_row is None:
        _update_queue_item(conn, int(item["id"]), status="skipped", pause_reason="Job no longer exists.")
        return {"status": "skipped"}
    job = _job_dict(job_row)
    apply_path = classify_apply_path(str(job.get("source") or ""), str(job.get("url") or ""))

    parked = parked_or_blocked_reason(job, settings=s)
    if parked:
        _update_queue_item(
            conn,
            int(item["id"]),
            status="parked",
            stage="parked",
            next_action="Leave this role parked",
            apply_path=apply_path,
            pause_reason=parked,
        )
        return {"status": "parked", "reason": parked}

    contact = contact_for_job(conn, job)
    if contact:
        unclear = bool(contact.get("unclear"))
        _update_queue_item(
            conn,
            int(item["id"]),
            status="paused",
            stage="contact_unclear" if unclear else "contact_started",
            next_action="Alex should check this unclear contact"
            if unclear
            else "Alex handles replies and calls",
            apply_path=apply_path,
            contact_started=1,
            pause_reason=(
                f"Unclear contact match: {contact['detail']}"
                if unclear
                else f"Contact already happened: {contact['detail']}"
            ),
        )
        return {"status": "paused", "reason": contact["reason"]}

    screening = evaluate_screening(
        job,
        settings=s,
        client=client if fetch_remote_questions else None,
        conn=conn,
    )

    known = load_known_answers(s)["answers"]
    answers = {**known, **screening.get("answers", {})}

    cv_export_id = item.get("cv_export_id")
    cv_html_path = item.get("cv_html_path") or ""
    cv_pdf_path = item.get("cv_pdf_path") or ""
    tailored = job_tailored_cv(conn, int(job["id"]))
    if not tailored["ok"]:
        pack = generate_tailored_pack(conn, job_id=int(job["id"]), settings=s, use_gemini=True)
        if not pack.get("ok"):
            reason = str(pack.get("reason") or "CV needed. Prepare a tailored CV for this role.")
            mark_job_cv_needed(conn, int(job["id"]), reason)
            _update_queue_item(
                conn,
                int(item["id"]),
                status="paused",
                stage="cv_needed",
                next_action="Prepare a tailored CV for this role",
                apply_path=apply_path,
                pause_reason=reason,
                cv_export_id=None,
                cv_html_path="",
                cv_pdf_path="",
                cv_used="",
            )
            return {"status": "paused", "reason": reason, "job_id": job["id"]}
        cv_export_id = pack.get("export_id")
        cv_html_path = pack.get("cv_html_path") or ""
        cv_pdf_path = pack.get("cv_pdf_path") or ""
        tailored = job_tailored_cv(conn, int(job["id"]))
    if tailored.get("ok"):
        cv_pdf_path = str(tailored["path"])
        cv_export_id = tailored.get("export_id") or cv_export_id
        html_from_export = ""
        if cv_export_id:
            export_row = conn.execute(
                "SELECT html_path FROM exports_log WHERE id = ?",
                (int(cv_export_id),),
            ).fetchone()
            if export_row is not None:
                html_from_export = str(export_row["html_path"] or "")
        cv_html_path = html_from_export or cv_pdf_path

    payload = build_application_payload(job, answers, cv_pdf_path=cv_pdf_path or cv_html_path)
    pause_reason = ""
    status = "prepared"
    stage = "cv_ready"
    next_action = "Wait for review before any submit"
    cv_used = cv_pdf_path or cv_html_path
    if is_generic_cv_filename(cv_used) or not tailored.get("ok"):
        reason = "CV needed. The generic base CV cannot be used."
        mark_job_cv_needed(conn, int(job["id"]), reason)
        _update_queue_item(
            conn,
            int(item["id"]),
            status="paused",
            stage="cv_needed",
            next_action="Prepare a tailored CV for this role",
            apply_path=apply_path,
            pause_reason=reason,
            cv_used="",
        )
        return {"status": "paused", "reason": reason, "job_id": job["id"]}
    library_block = cv_library_blocker(job, cv_used)
    if screening.get("paused"):
        status = "paused"
        stage = "needs_answer"
        next_action = "Add the missing answer"
        pause_reason = str(screening.get("pause_reason") or "Unknown screening question")
    elif library_block:
        status = "paused"
        stage = "blocked"
        next_action = "Do not submit this CV-Library application"
        pause_reason = library_block
    elif apply_path == "account_needed":
        status = "paused"
        stage = "blocked"
        next_action = "Leave queued until a reviewed sign-in path exists"
        pause_reason = "This board needs a job-board login. Accounts are not created automatically."
    elif apply_path != "direct_ats":
        status = "paused"
        stage = "blocked"
        next_action = "Leave queued and show the blocker"
        pause_reason = "This listing cannot be applied to from here yet."
    elif not cv_used:
        status = "paused"
        stage = "blocked"
        next_action = "Prepare the matching tailored CV"
        pause_reason = "No tailored CV is attached. Do not submit the wrong CV."

    gate = submission_gate(s)
    if status == "prepared" and not gate["allowed"]:
        status = "ready"
        stage = "ready"
        next_action = "Review this role before any application is sent"
        pause_reason = "Applications are not sent automatically."

    _update_queue_item(
        conn,
        int(item["id"]),
        status=status,
        stage=stage,
        next_action=next_action,
        pause_reason=pause_reason,
        apply_path=apply_path,
        cv_export_id=cv_export_id,
        cv_html_path=cv_html_path,
        cv_pdf_path=cv_pdf_path,
        cv_used=cv_used,
        answers_json=json.dumps(answers),
        questions_json=json.dumps(screening.get("questions") or []),
        payload_json=json.dumps(payload),
        prepared_at=utc_now_iso(),
        last_error="",
    )
    return {"status": status, "pause_reason": pause_reason, "job_id": job["id"]}


def submit_ready_items(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Submit prepared items only when the review gate is open. Default is a no-op."""
    s = settings or get_settings()
    gate = submission_gate(s)
    counts = {"attempted": 0, "submitted": 0, "blocked": 0, "failed": 0}
    if not gate["allowed"]:
        blocked = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM apply_queue q
            JOIN jobs j ON j.id = q.job_id
            WHERE q.status IN ('ready', 'prepared')
              AND {ACTIVE_QUEUE_JOB_SQL}
            """
        ).fetchone()[0]
        counts["blocked"] = int(blocked)
        return counts

    rows = conn.execute(
        f"""
        SELECT q.*, j.source, j.url, j.resolved_url, j.title, j.company, j.source_job_id, j.id AS job_pk
        FROM apply_queue q
        JOIN jobs j ON j.id = q.job_id
        WHERE q.status IN ('ready', 'prepared')
          AND {ACTIVE_QUEUE_JOB_SQL}
        ORDER BY q.id ASC
        """
    ).fetchall()
    for row in rows:
        job = {
            "id": row["job_pk"],
            "source": row["source"],
            "url": row["url"],
            "resolved_url": row["resolved_url"],
            "title": row["title"],
            "company": row["company"],
            "source_job_id": row["source_job_id"],
        }
        contact = contact_for_job(conn, job)
        if contact:
            _update_queue_item(
                conn,
                int(row["id"]),
                status="paused",
                pause_reason=f"Contact already happened: {contact['detail']}",
            )
            counts["blocked"] += 1
            continue
        payload = json.loads(row["payload_json"] or "{}")
        cv_used = str(row["cv_used"] or row["cv_pdf_path"] or row["cv_html_path"] or "")
        ready, cv_reason = job_ready_for_apply(conn, int(row["job_pk"]))
        library_block = cv_library_blocker(job, cv_used)
        if library_block or not cv_used or not ready or is_generic_cv_filename(cv_used):
            _update_queue_item(
                conn,
                int(row["id"]),
                status="paused",
                stage="cv_needed",
                next_action="Prepare a tailored CV for this role",
                pause_reason=library_block
                or cv_reason
                or "No tailored CV is attached. Do not submit the generic CV.",
            )
            counts["blocked"] += 1
            continue
        tailored = job_tailored_cv(conn, int(row["job_pk"]))
        payload["resume_path"] = tailored["path"]
        cv_used = tailored["path"]
        counts["attempted"] += 1
        result = submit_application(job, payload, settings=s, client=client)
        if result.get("ok"):
            # Applied is recorded only after a confirmation page or confirmation email.
            _update_queue_item(
                conn,
                int(row["id"]),
                status="awaiting_confirmation",
                stage="awaiting_confirmation",
                next_action="Wait for a confirmation page or confirmation email",
                submitted_at=utc_now_iso(),
                last_error="",
                pause_reason="",
            )
            counts["submitted"] += 1
        else:
            status = (
                "paused"
                if result.get("status") in ("needs_login", "needs_integration", "switched_off")
                else "failed"
            )
            _update_queue_item(
                conn,
                int(row["id"]),
                status=status,
                stage="blocked",
                next_action="Leave queued and show the blocker",
                last_error=str(result.get("message") or ""),
                pause_reason=str(result.get("message") or ""),
            )
            if status == "paused":
                counts["blocked"] += 1
            else:
                counts["failed"] += 1
    return counts


def process_apply_queue(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    fetch_remote_questions: bool = False,
) -> dict[str, Any]:
    """Queue strong jobs, build CVs, pause when needed, and submit only if reviewed and enabled."""
    s = settings or get_settings()
    close_stale_queue_entries(conn)
    queued = enqueue_best_jobs(conn, settings=s)
    conn.commit()
    prepared = 0
    paused = 0
    items = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT q.* FROM apply_queue q
            JOIN jobs j ON j.id = q.job_id
            WHERE q.status IN ('queued', 'paused', 'prepared', 'ready')
              AND {ACTIVE_QUEUE_JOB_SQL}
            ORDER BY q.id ASC
            """
        ).fetchall()
    ]
    for item in items:
        if item["status"] in ("prepared", "ready") and item.get("cv_html_path"):
            contact_job = conn.execute("SELECT * FROM jobs WHERE id = ?", (item["job_id"],)).fetchone()
            if contact_job and contact_for_job(conn, dict(contact_job)):
                prepare_queue_item(
                    conn,
                    item,
                    settings=s,
                    client=client,
                    fetch_remote_questions=fetch_remote_questions,
                )
                paused += 1
                conn.commit()
            continue
        conn.commit()
        result = prepare_queue_item(
            conn,
            item,
            settings=s,
            client=client,
            fetch_remote_questions=fetch_remote_questions,
        )
        conn.commit()
        prepared += 1
        if result.get("status") == "paused":
            paused += 1
    submitted = submit_ready_items(conn, settings=s, client=client)
    return {
        "queued": queued,
        "prepared": prepared,
        "paused": paused,
        "submit": submitted,
        "submission": submission_gate(s),
    }


def plain_pause_reason(reason: str) -> str:
    text = str(reason or "")
    if "AUTO_APPLY" in text or "review flags" in text.lower():
        return "Applications are not sent automatically."
    return text


def close_stale_queue_entries(conn: sqlite3.Connection) -> int:
    """Mark queue rows that are no longer being applied for as skipped. Safe to run more than once."""
    placeholders = ", ".join("?" for _ in QUEUE_STALE_CLOSE_STATUSES)
    now = utc_now_iso()
    cur = conn.execute(
        f"""
        UPDATE apply_queue
        SET status = 'skipped',
            stage = 'skipped',
            next_action = 'No longer applying for this role',
            pause_reason = 'This role is no longer open for applying.',
            updated_at = ?
        WHERE status IN ({placeholders})
          AND job_id IN (
            SELECT j.id
            FROM jobs j
            JOIN apply_queue q ON q.job_id = j.id
            WHERE NOT ({ACTIVE_QUEUE_JOB_SQL})
          )
        """,
        [now, *QUEUE_STALE_CLOSE_STATUSES],
    )
    return int(cur.rowcount or 0)


def list_queue(conn: sqlite3.Connection, status: str = "") -> list[dict[str, Any]]:
    open_placeholders = ", ".join("?" for _ in QUEUE_OPEN_STATUSES)
    sql = f"""
        SELECT q.*, j.title, j.company, j.fit_score, j.recommendation, j.url, j.location
        FROM apply_queue q
        JOIN jobs j ON j.id = q.job_id
        WHERE q.status IN ({open_placeholders})
          AND {ACTIVE_QUEUE_JOB_SQL}
    """
    params: list[Any] = list(QUEUE_OPEN_STATUSES)
    if status:
        sql += " AND q.status = ?"
        params.append(status)
    sql += " ORDER BY j.fit_score DESC, q.id DESC"
    items = [dict(r) for r in conn.execute(sql, params).fetchall()]
    visible: list[dict[str, Any]] = []
    for item in items:
        ready, _reason = job_ready_for_apply(conn, int(item["job_id"]))
        if not ready:
            continue
        item["pause_reason"] = plain_pause_reason(str(item.get("pause_reason") or ""))
        action = str(item.get("next_action") or "")
        if "Ask Alex" in action:
            item["next_action"] = "Add the missing answer"
        tailored = job_tailored_cv(conn, int(item["job_id"]))
        item["cv_filename"] = tailored.get("filename") or ""
        visible.append(item)
    return visible


def mark_manual_contact(
    conn: sqlite3.Connection,
    job_id: int,
    summary: str = "Alex contacted the employer",
) -> dict[str, Any]:
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        return {"ok": False, "message": "Job not found."}
    record_contact_event(
        conn,
        direction="from_candidate",
        source="manual",
        summary=summary,
        employer=str(job["company"] or ""),
        role=str(job["title"] or ""),
        job_id=job_id,
    )
    conn.execute(
        """
        UPDATE apply_queue
        SET status = 'paused', pause_reason = ?, updated_at = ?
        WHERE job_id = ?
        """,
        ("Contact already happened: Alex contacted the employer.", utc_now_iso(), job_id),
    )
    conn.execute(
        """
        UPDATE apply_queue
        SET contact_started = 1,
            stage = 'contact_started',
            next_action = 'Alex handles replies and calls'
        WHERE job_id = ?
        """,
        (job_id,),
    )
    return {"ok": True, "job_id": job_id}


def record_application_confirmation(
    conn: sqlite3.Connection,
    *,
    employer: str,
    role: str = "",
    confirmation_text: str,
    source: str,
) -> dict[str, Any]:
    """Mark Applied only after a confirmation page or confirmation email."""
    company_norm = normalise_company(employer)
    if not company_norm:
        return {"ok": False, "message": "No employer to match."}
    rows = conn.execute(
        """
        SELECT q.id, j.title, j.company
        FROM apply_queue q
        JOIN jobs j ON j.id = q.job_id
        WHERE j.company_norm = ?
          AND q.status IN ('awaiting_confirmation', 'ready', 'prepared', 'queued')
        """,
        (company_norm,),
    ).fetchall()
    role_low = (role or "").lower()
    updated = 0
    for row in rows:
        title_low = str(row["title"] or "").lower()
        if role_low and title_low and role_low not in title_low and title_low not in role_low:
            continue
        _update_queue_item(
            conn,
            int(row["id"]),
            status="applied",
            stage="applied",
            next_action="Wait. Applying is not reaching out.",
            confirmation_text=confirmation_text,
            confirmation_source=source,
            applied_at=utc_now_iso(),
            pause_reason="",
        )
        updated += 1
    return {"ok": True, "updated": updated}
