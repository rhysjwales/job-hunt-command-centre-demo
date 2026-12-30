"""Detect employer contact so automation stops on that role.

Submitting an application is not reaching out. Job alerts, application-received
confirmations, login codes, and Workday username-change notices do not count as
contact. Recruiter or hiring-manager email, interview invites, screening requests,
and calls Alex mentions do stop the role. An unclear match stops the role and flags it.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.db import utc_now_iso
from app.engine.normalize import normalise_company

CONTACT_OUTCOMES = ("interview", "in_progress", "offer")
OWN_EMAILS = ("alex.morgan@example.com", "alex-morgan.example")

NON_CONTACT_MARKERS = (
    "job alert",
    "jobs you may be interested",
    "thank you for applying",
    "thanks for applying",
    "thank you for your application",
    "application received",
    "we have received your application",
    "application confirmation",
    "successfully submitted your application",
    "login code",
    "verification code",
    "one-time code",
    "one time code",
    "security code",
    "username change",
    "your username has been changed",
    "workday username",
)

CONTACT_MARKERS = (
    "interview",
    "screening",
    "hiring manager",
    "recruiter",
    "invite you",
    "invitation to",
    "schedule a call",
    "book a call",
    "please call",
    "assessment centre",
)


def record_contact_event(
    conn: sqlite3.Connection,
    *,
    direction: str,
    source: str,
    summary: str,
    employer: str = "",
    role: str = "",
    job_id: int | None = None,
    application_id: int | None = None,
    occurred_at: str | None = None,
) -> int:
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO contact_events (
            job_id, application_id, employer, employer_norm, role,
            direction, source, summary, occurred_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            application_id,
            employer,
            normalise_company(employer),
            role,
            direction,
            source,
            summary,
            occurred_at or now,
            now,
        ),
    )
    return int(cur.lastrowid or 0)


def _email_looks_like_alex(sender: str) -> bool:
    low = (sender or "").lower()
    return any(token in low for token in OWN_EMAILS)


def classify_contact_signal(subject: str, body: str = "", proposal_type: str = "") -> str:
    """Return contact, confirmation, ignore, or unclear."""
    hay = f"{subject}\n{body}\n{proposal_type}".lower()
    if proposal_type in ("Alert",) or any(marker in hay for marker in NON_CONTACT_MARKERS):
        if proposal_type == "Receipt" or any(
            marker in hay
            for marker in (
                "thank you for applying",
                "application received",
                "application confirmation",
                "successfully submitted",
            )
        ):
            return "confirmation"
        return "ignore"
    if proposal_type in ("Interview", "Offer", "Rejected"):
        return "contact"
    if any(marker in hay for marker in CONTACT_MARKERS):
        return "contact"
    if proposal_type == "Other":
        return "unclear"
    return "ignore"


def note_email_contact(
    conn: sqlite3.Connection,
    *,
    sender: str,
    subject: str,
    proposal_type: str,
    matched_application_id: int | None,
    snippet: str = "",
) -> dict[str, Any] | None:
    """Record contact from ingested mail. Never replies and never sends."""
    signal = classify_contact_signal(subject, snippet, proposal_type)
    employer = ""
    role = ""
    if matched_application_id:
        app = conn.execute(
            "SELECT id, employer, role FROM applications WHERE id = ?",
            (matched_application_id,),
        ).fetchone()
        if app:
            employer = str(app["employer"] or "")
            role = str(app["role"] or "")

    if signal == "confirmation":
        from app.engine.apply_queue import record_application_confirmation

        record_application_confirmation(
            conn,
            employer=employer,
            role=role,
            confirmation_text=subject,
            source="confirmation_email",
        )
        return None
    if signal == "ignore":
        return None

    direction = "from_candidate" if _email_looks_like_alex(sender) else "from_employer"
    if signal == "unclear" or (signal == "contact" and not matched_application_id and not employer):
        event_id = record_contact_event(
            conn,
            direction=direction,
            source="email_unclear",
            summary=f"Unclear match: {subject}".strip(),
            employer=employer,
            role=role,
            application_id=matched_application_id,
        )
        if employer:
            conn.execute(
                """
                UPDATE apply_queue
                SET status = 'paused',
                    contact_started = 1,
                    stage = 'contact_unclear',
                    next_action = 'Alex should check this unclear contact',
                    pause_reason = ?,
                    updated_at = ?
                WHERE job_id IN (SELECT id FROM jobs WHERE company_norm = ?)
                """,
                (f"Unclear contact match: {subject}", utc_now_iso(), normalise_company(employer)),
            )
        return {"id": event_id, "direction": direction, "employer": employer, "unclear": True}

    event_id = record_contact_event(
        conn,
        direction=direction,
        source="email",
        summary=f"{proposal_type}: {subject}".strip(),
        employer=employer,
        role=role,
        application_id=matched_application_id,
    )
    if employer:
        conn.execute(
            """
            UPDATE apply_queue
            SET status = 'paused',
                contact_started = 1,
                stage = 'contact_started',
                next_action = 'Alex handles replies and calls',
                pause_reason = ?,
                updated_at = ?
            WHERE job_id IN (SELECT id FROM jobs WHERE company_norm = ?)
            """,
            (f"Contact already happened: {subject}", utc_now_iso(), normalise_company(employer)),
        )
    return {"id": event_id, "direction": direction, "employer": employer}


def contact_for_job(conn: sqlite3.Connection, job: dict[str, Any]) -> dict[str, Any] | None:
    """Return the first contact reason that should pause automation for this job."""
    company = str(job.get("company") or "")
    title = str(job.get("title") or "")
    company_norm = normalise_company(company)
    job_id = int(job["id"]) if job.get("id") is not None else None

    if job_id is not None:
        event = conn.execute(
            """
            SELECT * FROM contact_events
            WHERE job_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        if event:
            return {
                "reason": "contact_recorded",
                "detail": str(event["summary"] or event["direction"]),
                "unclear": str(event["source"] or "") == "email_unclear",
            }

    if company_norm:
        event = conn.execute(
            """
            SELECT * FROM contact_events
            WHERE employer_norm = ?
            ORDER BY id DESC LIMIT 1
            """,
            (company_norm,),
        ).fetchone()
        if event:
            return {
                "reason": "employer_contact",
                "detail": str(event["summary"] or event["direction"]),
                "unclear": str(event["source"] or "") == "email_unclear",
            }

        app = conn.execute(
            """
            SELECT id, employer, role, outcome_category, status_raw, notes
            FROM applications
            WHERE employer_norm = ?
            ORDER BY id DESC
            """,
            (company_norm,),
        ).fetchall()
        title_low = title.lower()
        for row in app:
            outcome = str(row["outcome_category"] or "")
            status = str(row["status_raw"] or "").lower()
            notes = str(row["notes"] or "").lower()
            role_low = str(row["role"] or "").lower()
            same_role = (not title_low) or (title_low in role_low) or (role_low in title_low)
            if not same_role and outcome not in CONTACT_OUTCOMES:
                continue
            if outcome in CONTACT_OUTCOMES:
                return {
                    "reason": "application_in_progress",
                    "detail": f"{row['employer']} is already at {outcome}.",
                }
            if any(
                token in status or token in notes
                for token in ("recruiter", "interview", "call held", "spoke", "screening", "hiring manager")
            ):
                return {
                    "reason": "application_notes_show_contact",
                    "detail": str(row["status_raw"] or row["notes"] or "Contact noted"),
                }

        proposal = conn.execute(
            """
            SELECT proposal_type, subject, snippet, matched_label, match_confidence
            FROM email_proposals
            WHERE matched_application_id IN (
                SELECT id FROM applications WHERE employer_norm = ?
            )
            ORDER BY id DESC LIMIT 1
            """,
            (company_norm,),
        ).fetchone()
        if proposal:
            signal = classify_contact_signal(
                str(proposal["subject"] or ""),
                str(proposal["snippet"] or ""),
                str(proposal["proposal_type"] or ""),
            )
            if signal == "contact":
                return {
                    "reason": "employer_email",
                    "detail": f"{proposal['proposal_type']}: {proposal['subject']}",
                }
            if signal == "unclear":
                return {
                    "reason": "unclear_contact",
                    "detail": f"Unclear match: {proposal['subject']}",
                    "unclear": True,
                }
    return None
