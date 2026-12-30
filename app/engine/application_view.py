"""Read-only helpers for fuller application pages."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from app.engine.normalize import employers_match, normalise_company, normalise_title

_JOIN_LINK = re.compile(
    r"https://(?:teams\.microsoft\.com|meet\.google\.com|[\w.-]*zoom\.us)/[^\s<>\"]+",
    re.I,
)
_ROUND = re.compile(
    r"\b((?:first|second|third|final|1st|2nd|3rd)\s+(?:round|interview)|interview\s+(?:round\s+)?\d+)\b",
    re.I,
)
_INTERVIEWER = re.compile(
    r"\b(?:interviewer|interview with|panel)\s*[:\-]?\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)",
)
_DATE = re.compile(
    r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{4})\b",
    re.I,
)
_INTERVIEW_WORD = re.compile(r"\b(interview|interviewer|panel|round)\b", re.I)


def likely_duplicate_applications(
    conn: sqlite3.Connection, application: dict[str, Any]
) -> list[dict[str, Any]]:
    employer_norm = str(
        application.get("employer_norm") or normalise_company(str(application.get("employer") or ""))
    )
    role_norm = str(application.get("role_norm") or normalise_title(str(application.get("role") or "")))
    if not employer_norm or not role_norm:
        return []
    rows = conn.execute(
        """
        SELECT id, role, employer, date_applied, outcome_category, status_raw
        FROM applications
        WHERE employer_norm = ? AND role_norm = ? AND id != ?
        ORDER BY id
        """,
        (employer_norm, role_norm, int(application["id"])),
    ).fetchall()
    return [dict(r) for r in rows]


def matched_job_for_application(
    conn: sqlite3.Connection, application: dict[str, Any]
) -> dict[str, Any] | None:
    url = str(application.get("canonical_url") or "").strip()
    if url:
        row = conn.execute(
            "SELECT * FROM jobs WHERE canonical_url = ? OR url = ? OR resolved_url = ? ORDER BY id DESC LIMIT 1",
            (url, url, url),
        ).fetchone()
        if row is not None:
            return dict(row)
    employer = str(application.get("employer") or "")
    role_norm = str(application.get("role_norm") or normalise_title(str(application.get("role") or "")))
    if not employer.strip() or not role_norm:
        return None
    rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
    for row in rows:
        job_title = str(row["title_norm"] or normalise_title(str(row["title"] or "")))
        if job_title == role_norm and employers_match(employer, str(row["company"] or "")):
            return dict(row)
    return None


def interview_details(application: dict[str, Any], emails: list[dict[str, Any]]) -> dict[str, str]:
    hay = "\n".join(
        [
            str(application.get("status_raw") or ""),
            str(application.get("notes") or ""),
            *[f"{e.get('subject', '')}\n{e.get('snippet', '')}" for e in emails],
        ]
    )
    details = {"date": "", "round": "", "interviewer": "", "join_link": ""}
    if str(application.get("outcome_category") or "") in {"interview", "in_progress", "offer"}:
        details["date"] = _interview_date(hay)
    round_match = _ROUND.search(hay)
    if round_match:
        details["round"] = round_match.group(1)
    interviewer = _INTERVIEWER.search(hay)
    if interviewer:
        details["interviewer"] = interviewer.group(1)
    link = _JOIN_LINK.search(hay)
    if link:
        details["join_link"] = link.group(0).rstrip(").,;")
    return details


def _interview_date(hay: str) -> str:
    """Return a date only when the same sentence also mentions the interview."""
    for sentence in re.split(r"[.\n]", hay or ""):
        if not _INTERVIEW_WORD.search(sentence):
            continue
        found = _DATE.search(sentence)
        if found:
            return found.group(1)
    return ""


def contact_events_for_application(
    conn: sqlite3.Connection, application: dict[str, Any]
) -> list[dict[str, str]]:
    rows = conn.execute(
        """
        SELECT occurred_at, summary, direction, source, employer, role
        FROM contact_events
        WHERE application_id = ? OR (application_id IS NULL AND employer_norm = ?)
        ORDER BY occurred_at, id
        """,
        (int(application["id"]), str(application.get("employer_norm") or "")),
    ).fetchall()
    events: list[dict[str, str]] = []
    for row in rows:
        detail = str(row["summary"] or "").strip()
        who = str(row["employer"] or application.get("employer") or "").strip()
        if not detail and not who:
            continue
        events.append(
            {
                "when": str(row["occurred_at"] or ""),
                "who": who,
                "detail": detail or str(row["direction"] or ""),
                "source": str(row["source"] or ""),
            }
        )
    return events


def application_timeline(
    conn: sqlite3.Connection,
    application: dict[str, Any],
    emails: list[dict[str, Any]],
) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    applied = str(application.get("date_applied") or application.get("date_applied_raw") or "")
    if applied:
        events.append(
            {"when": applied, "label": "Applied", "detail": str(application.get("applied_via_raw") or "")}
        )
    for email in emails:
        events.append(
            {
                "when": str(email.get("received_at") or email.get("created_at") or ""),
                "label": "Email",
                "detail": str(email.get("subject") or ""),
            }
        )
    contacts = conn.execute(
        """
        SELECT occurred_at, summary, direction, source
        FROM contact_events
        WHERE application_id = ? OR employer_norm = ?
        ORDER BY occurred_at, id
        """,
        (int(application["id"]), str(application.get("employer_norm") or "")),
    ).fetchall()
    for row in contacts:
        events.append(
            {
                "when": str(row["occurred_at"] or ""),
                "label": "Contact",
                "detail": str(row["summary"] or row["direction"] or ""),
            }
        )
    if application.get("outcome_date"):
        events.append(
            {
                "when": str(application.get("outcome_date") or ""),
                "label": "Status",
                "detail": str(application.get("status_raw") or application.get("outcome_category") or ""),
            }
        )
    events.sort(key=lambda item: item.get("when") or "")
    return events


def cv_sent_for_application(conn: sqlite3.Connection, job: dict[str, Any] | None) -> dict[str, str]:
    if not job:
        return {}
    queue = conn.execute(
        "SELECT cv_used, cv_html_path, cv_pdf_path, status, stage FROM apply_queue WHERE job_id = ?",
        (int(job["id"]),),
    ).fetchone()
    if queue is not None and str(queue["cv_used"] or "").strip():
        return {
            "kind": "sent",
            "heading": "CV sent",
            "label": str(queue["cv_used"]),
            "status": str(queue["status"] or ""),
        }
    export = conn.execute(
        """
        SELECT id, title, html_path, pdf_path
        FROM exports_log
        WHERE export_type = 'tailored_pack' AND job_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (int(job["id"]),),
    ).fetchone()
    if export is None and queue is not None and (queue["cv_html_path"] or queue["cv_pdf_path"]):
        return {
            "kind": "draft",
            "heading": "CV draft",
            "label": "DRAFT for Alex to review",
            "status": str(queue["status"] or ""),
        }
    if export is None:
        return {}
    return {
        "kind": "draft",
        "heading": "CV draft",
        "label": "DRAFT for Alex to review",
        "export_id": str(export["id"]),
        "html_path": str(export["html_path"] or ""),
        "pdf_path": str(export["pdf_path"] or ""),
    }
