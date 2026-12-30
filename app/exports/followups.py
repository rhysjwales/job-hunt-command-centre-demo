"""Follow-up queue and polite British English email draft generator (copy only, never sends)."""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import date, timedelta
from typing import Any

from app.db import utc_now_iso
from app.engine.normalize import clean_generated_text


def working_days_between(start_date: date, end_date: date) -> int:
    """Count weekdays (Monday to Friday) strictly after start_date up to end_date."""
    if end_date <= start_date:
        return 0
    count = 0
    cur = start_date
    while cur < end_date:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            count += 1
    return count


def calendar_days_between(start_date: date, end_date: date) -> int:
    """Count calendar days from start_date to end_date."""
    return max(0, (end_date - start_date).days)


def build_followup_email_draft(app_row: dict[str, Any]) -> dict[str, str]:
    """Build a polite, copyable British English follow-up draft signed Alex Morgan, alex.morgan@example.com."""
    role = clean_generated_text(str(app_row.get("role") or "the role"))
    employer = clean_generated_text(str(app_row.get("employer") or "your team"))
    ref = clean_generated_text(str(app_row.get("reference") or "").strip())
    applied_iso = str(app_row.get("date_applied") or "")
    applied_display = applied_iso
    with contextlib.suppress(ValueError):
        applied_display = date.fromisoformat(applied_iso[:10]).strftime("%d %B %Y")

    ref_clause = f" (Ref: {ref})" if ref else ""
    subject = clean_generated_text(f"Following up on my application: {role}{ref_clause} - Alex Morgan")
    body = clean_generated_text(
        f"Hello {employer} Recruitment Team,\n\n"
        f"I hope you are well. I am writing to follow up on my application for the {role}{ref_clause} "
        f"position, which I submitted on {applied_display}.\n\n"
        f"I remain very interested in this opportunity and would welcome the chance to discuss how my "
        f"experience in Identity and Access Management, access governance, and enterprise application support "
        f"experience could support your team. Please let me know if any additional information would be helpful.\n\n"
        f"Thank you for your time and consideration.\n\n"
        f"Kind regards,\n"
        f"Alex Morgan\n"
        f"alex.morgan@example.com\n"
        f"07700 900123"
    )
    return {"subject": subject, "body": body}


def _awaiting_rows(
    conn: sqlite3.Connection,
    include_completed: bool = False,
    include_archived: bool = False,
) -> list[sqlite3.Row]:
    where_done = "" if include_completed else "AND (followed_up_at IS NULL OR followed_up_at = '')"
    where_archived = (
        "" if include_archived else "AND (followup_archived_at IS NULL OR followup_archived_at = '')"
    )
    return list(
        conn.execute(
            f"""
            SELECT * FROM applications
            WHERE outcome_category = 'awaiting'
              AND date_applied IS NOT NULL
              AND date_uncertain = 0
              {where_done}
              {where_archived}
            ORDER BY date_applied ASC
            """
        ).fetchall()
    )


def _decorate_followup(row: sqlite3.Row, ref_day: date) -> dict[str, Any] | None:
    try:
        applied_d = date.fromisoformat(str(row["date_applied"])[:10])
    except ValueError:
        return None
    item = dict(row)
    item["working_days_elapsed"] = working_days_between(applied_d, ref_day)
    item["calendar_days_elapsed"] = calendar_days_between(applied_d, ref_day)
    item["draft"] = build_followup_email_draft(item)
    return item


def get_due_followups(
    conn: sqlite3.Connection,
    min_working_days: int = 6,
    today: date | None = None,
    include_completed: bool = False,
) -> list[dict[str, Any]]:
    """Return awaiting applications older than min_working_days with copyable follow-up drafts."""
    ref_day = today or date.today()
    due: list[dict[str, Any]] = []
    for r in _awaiting_rows(conn, include_completed=include_completed):
        item = _decorate_followup(r, ref_day)
        if item is None:
            continue
        if int(item["working_days_elapsed"]) >= min_working_days:
            due.append(item)

    due.sort(key=lambda x: (-int(x["working_days_elapsed"]), str(x["date_applied"])))
    return due


def get_followup_buckets(
    conn: sqlite3.Connection,
    today: date | None = None,
    include_completed: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Split awaiting applications into actionable, waiting, and likely ghosted groups."""
    ref_day = today or date.today()
    buckets: dict[str, list[dict[str, Any]]] = {
        "actionable": [],
        "waiting": [],
        "ghosted": [],
    }
    for r in _awaiting_rows(conn, include_completed=include_completed):
        item = _decorate_followup(r, ref_day)
        if item is None:
            continue
        days = int(item["calendar_days_elapsed"])
        if 7 <= days <= 21:
            buckets["actionable"].append(item)
        elif 22 <= days <= 30:
            buckets["waiting"].append(item)
        elif days > 30:
            buckets["ghosted"].append(item)
    for key in buckets:
        buckets[key].sort(key=lambda x: (-int(x["calendar_days_elapsed"]), str(x["date_applied"])))
    return buckets


def mark_application_followed_up(conn: sqlite3.Connection, application_id: int) -> bool:
    """Record that Alex manually sent a follow-up for this application."""
    cur = conn.execute(
        "UPDATE applications SET followed_up_at = ?, updated_at = ? WHERE id = ?",
        (utc_now_iso(), utc_now_iso(), application_id),
    )
    return cur.rowcount > 0


def archive_stale_followup(conn: sqlite3.Connection, application_id: int) -> bool:
    """Archive a stale follow-up locally so it leaves the active queue."""
    cur = conn.execute(
        """
        UPDATE applications
        SET followup_archived_at = ?, updated_at = ?
        WHERE id = ?
          AND outcome_category = 'awaiting'
        """,
        (utc_now_iso(), utc_now_iso(), application_id),
    )
    return cur.rowcount > 0
