"""Interactive Kanban board (v3.0) across tracker lists, collected jobs and applications."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from typing import Any

from app.db import utc_now_iso
from app.engine.cv_guard import (
    application_cv_record,
    attach_cv_filename_to_new_application,
    block_reason_for_applied_move,
    job_tailored_cv,
    matched_job_id_for_application,
)
from app.engine.normalize import normalise_company, normalise_title
from app.integrations.sheets_tracker import (
    TAB_APPLIED,
    TAB_IN_PROGRESS,
    TAB_NOT_APPLYING,
    TAB_REJECTED,
    TAB_SHORTLIST,
    queue_status_update,
    tracker_already_has_matching_row,
)

STAGES: tuple[tuple[str, str], ...] = (
    ("shortlist", "Shortlist"),
    ("applied", "Awaiting reply"),
    ("in_progress", "In progress"),
    ("offer", "Offer"),
    ("rejected", "Rejected"),
    ("not_applying", "Not Applying"),
)
STAGE_KEYS = tuple(k for k, _ in STAGES)
STAGE_LABELS = dict(STAGES)


def _kept_tracker_status(current: str, coarse: str) -> str:
    text = (current or "").strip()
    coarse_labels = {label.lower() for label in STAGE_LABELS.values()}
    coarse_labels.update({"interview", "in progress", "applied", "offer", "rejected", "awaiting"})
    if text and text.lower() not in coarse_labels:
        return text
    return coarse


STAGE_TO_TAB = {
    "shortlist": TAB_SHORTLIST,
    "applied": TAB_APPLIED,
    "in_progress": TAB_IN_PROGRESS,
    "offer": TAB_IN_PROGRESS,
    "rejected": TAB_REJECTED,
    "not_applying": TAB_NOT_APPLYING,
}

STAGE_TO_OUTCOME = {
    "applied": "awaiting",
    "in_progress": "in_progress",
    "offer": "offer",
    "rejected": "rejected",
}


def _days_since(value: str | None, today: date | None = None) -> int | None:
    if not value:
        return None
    try:
        d = date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
    days = max(0, ((today or date.today()) - d).days)
    if days > 180:
        return None
    return days


def _salary_text(row: sqlite3.Row | dict[str, Any]) -> str:
    keys = row.keys()
    raw = ""
    if "salary_raw" in keys:
        raw = str(row["salary_raw"] or "")
    if not raw and "type_pay_raw" in keys:
        raw = str(row["type_pay_raw"] or "")
    return raw


def application_stage(row: sqlite3.Row | dict[str, Any]) -> str:
    cat = str(row["outcome_category"] or "awaiting")
    if cat == "offer":
        return "offer"
    if cat in ("interview", "in_progress"):
        return "in_progress"
    if cat == "rejected":
        return "rejected"
    if cat in ("withdrawn", "closed"):
        return "not_applying"
    return "applied"


def _fit_lookup(conn: sqlite3.Connection) -> dict[tuple[str, str], int]:
    lookup: dict[tuple[str, str], int] = {}
    for r in conn.execute(
        "SELECT company_norm, title_norm, fit_score FROM jobs WHERE fit_score > 0"
    ).fetchall():
        lookup[(str(r["company_norm"]), str(r["title_norm"]))] = int(r["fit_score"])
    return lookup


def build_kanban(
    conn: sqlite3.Connection,
    q: str = "",
    min_fit: int = 0,
    hide_closed: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """Build Kanban columns with cards from tracker_items, jobs and applications."""
    fit = _fit_lookup(conn)
    cards: list[dict[str, Any]] = []

    for r in conn.execute(
        """
        SELECT id, list_type, employer, role, location_work_pattern, type_pay_raw, date_found,
               updated_at, url, kanban_stage, priority
        FROM tracker_items
        """
    ).fetchall():
        override = str(r["kanban_stage"] or "")
        if override == "hidden":
            continue
        stage = (
            override
            if override in STAGE_KEYS
            else ("shortlist" if r["list_type"] == "shortlist" else "not_applying")
        )
        cards.append(
            {
                "kind": "tracker",
                "id": int(r["id"]),
                "stage": stage,
                "company": str(r["employer"] or ""),
                "title": str(r["role"] or ""),
                "location": str(r["location_work_pattern"] or ""),
                "salary": _salary_text(r),
                "fit_score": fit.get(
                    (normalise_company(str(r["employer"])), normalise_title(str(r["role"])))
                ),
                "days": _days_since(r["date_found"] or r["updated_at"], today),
                "days_label": "found",
                "detail_url": str(r["url"] or ""),
                "external": True,
                "priority": str(r["priority"] or ""),
            }
        )

    for r in conn.execute(
        """
        SELECT id, company, title, location, salary_raw, fit_score, first_seen, user_status,
               kanban_stage, dedupe_status, dedupe_override
        FROM jobs
        WHERE user_status != 'dismissed' OR kanban_stage != ''
        """
    ).fetchall():
        override = str(r["kanban_stage"] or "")
        if override == "hidden":
            continue
        if override in STAGE_KEYS:
            stage = override
        elif r["user_status"] == "shortlisted":
            stage = "shortlist"
        else:
            continue
        if r["dedupe_status"] not in ("new",) and not r["dedupe_override"] and not override:
            continue
        tailored = job_tailored_cv(conn, int(r["id"]))
        cards.append(
            {
                "kind": "job",
                "id": int(r["id"]),
                "stage": stage,
                "company": str(r["company"] or ""),
                "title": str(r["title"] or ""),
                "location": str(r["location"] or ""),
                "salary": _salary_text(r),
                "fit_score": int(r["fit_score"] or 0) or None,
                "days": _days_since(r["first_seen"], today),
                "days_label": "seen",
                "detail_url": f"/jobs/{int(r['id'])}",
                "external": False,
                "priority": "",
                "cv_filename": tailored.get("filename") or "",
                "no_tailored_cv": not tailored["ok"],
                "cv_issue_reason": "" if tailored["ok"] else tailored.get("reason") or "CV needed",
            }
        )

    for r in conn.execute(
        """
        SELECT *
        FROM applications
        """
    ).fetchall():
        override = str(r["kanban_stage"] or "")
        stage = override if override in STAGE_KEYS else application_stage(r)
        ref_date = (
            r["outcome_date"]
            if stage in ("rejected", "offer", "in_progress") and r["outcome_date"]
            else r["date_applied"]
        )
        cv_record = application_cv_record(conn, r)
        cards.append(
            {
                "kind": "application",
                "id": int(r["id"]),
                "stage": stage,
                "company": str(r["employer"] or ""),
                "title": str(r["role"] or ""),
                "location": str(r["location_work_pattern"] or ""),
                "salary": _salary_text(r),
                "fit_score": fit.get(
                    (normalise_company(str(r["employer"])), normalise_title(str(r["role"])))
                ),
                "days": _days_since(ref_date or r["updated_at"], today),
                "days_label": "applied" if ref_date == r["date_applied"] else "updated",
                "detail_url": f"/applications/{int(r['id'])}",
                "external": False,
                "priority": str(r["outcome_category"] or ""),
                "notes": str(r["notes"] or ""),
                "cv_filename": str(r["cv_filename"] or cv_record.get("filename") or ""),
                "legacy_generic_cv": int(r["legacy_generic_cv"] or 0) == 1,
                "no_tailored_cv": (not cv_record["ok"]) and int(r["legacy_generic_cv"] or 0) != 1,
                "cv_issue_reason": ""
                if cv_record["ok"]
                else (cv_record.get("reason") or "no tailored CV recorded"),
                "linked_job_id": cv_record.get("job_id") or matched_job_id_for_application(conn, r),
            }
        )

    needle = q.strip().lower()
    filtered = []
    for c in cards:
        if needle and needle not in f"{c['company']} {c['title']} {c['location']}".lower():
            continue
        if min_fit and (c["fit_score"] is None or int(c["fit_score"]) < min_fit):
            continue
        if hide_closed and c["stage"] in ("rejected", "not_applying"):
            continue
        filtered.append(c)

    rank = {"application": 0, "tracker": 1, "job": 2}
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for c in filtered:
        key = (normalise_company(str(c["company"])), normalise_title(str(c["title"])))
        current = deduped.get(key)
        if current is None or rank.get(str(c["kind"]), 9) < rank.get(str(current["kind"]), 9):
            deduped[key] = c
    filtered = list(deduped.values())

    columns = []
    for stage_key, stage_label in STAGES:
        col_cards = [c for c in filtered if c["stage"] == stage_key]
        col_cards.sort(key=lambda c: (-(c["fit_score"] or 0), c["days"] if c["days"] is not None else 9999))
        columns.append({"key": stage_key, "label": stage_label, "cards": col_cards, "count": len(col_cards)})
    return {"columns": columns, "total": len(filtered)}


def _stage_writeback(
    conn: sqlite3.Connection,
    application_id: int | None,
    from_stage: str,
    to_stage: str,
    label: str,
    tracker_item_id: int | None = None,
    job_id: int | None = None,
) -> int:
    """Stage a pending human-approved Sheets write-back proposal for a Kanban move (never writes to Sheets)."""
    target_tab = STAGE_TO_TAB.get(to_stage, TAB_APPLIED)
    if application_id is not None and to_stage in ("applied", "in_progress", "offer", "rejected"):
        return queue_status_update(
            conn,
            application_id=application_id,
            new_status=STAGE_LABELS[to_stage],
            target_tab=target_tab,
        )
    if tracker_already_has_matching_row(
        conn,
        employer=label.split(" - ", 1)[0] if " - " in label else "",
        role=label.split(" - ", 1)[1] if " - " in label else label,
        url="",
        application_id=application_id,
    ):
        payload = {
            "origin": "kanban",
            "from_stage": from_stage,
            "to_stage": to_stage,
            "label": label,
            "tracker_item_id": tracker_item_id,
            "job_id": job_id,
            "proposed_status": STAGE_LABELS.get(to_stage, to_stage),
            "note": "Tracker already has a matching row. Write-back superseded and not applied.",
        }
        cur = conn.execute(
            """
            INSERT INTO sheet_writeback_queue (kind, application_id, target_tab, payload_json, status, created_at, resolved_at, result_message)
            VALUES ('kanban_move', ?, ?, ?, 'superseded', ?, ?, ?)
            """,
            (
                application_id,
                target_tab,
                json.dumps(payload),
                utc_now_iso(),
                utc_now_iso(),
                "Superseded: the tracker already has a matching row.",
            ),
        )
        return int(cur.lastrowid or 0)
    payload = {
        "origin": "kanban",
        "from_stage": from_stage,
        "to_stage": to_stage,
        "label": label,
        "tracker_item_id": tracker_item_id,
        "job_id": job_id,
        "proposed_status": STAGE_LABELS.get(to_stage, to_stage),
        "note": "Kanban move staged for review. Preview before applying; nothing is written to Google Sheets automatically.",
    }
    cur = conn.execute(
        """
        INSERT INTO sheet_writeback_queue (kind, application_id, target_tab, payload_json, status, created_at)
        VALUES ('kanban_move', ?, ?, ?, 'pending', ?)
        """,
        (application_id, target_tab, json.dumps(payload), utc_now_iso()),
    )
    return int(cur.lastrowid or 0)


def _existing_application_for_promotion(
    conn: sqlite3.Connection,
    *,
    kind: str,
    card_id: int,
    employer: str,
    role: str,
) -> sqlite3.Row | None:
    """Reuse an application already created for this job, or the same role in the last few days."""
    by_key = conn.execute(
        "SELECT id, status_raw FROM applications WHERE external_key = ? LIMIT 1",
        (f"kanban:{kind}:{card_id}",),
    ).fetchone()
    if by_key is not None:
        return by_key
    if kind == "job":
        by_job = conn.execute(
            "SELECT id, status_raw FROM applications WHERE job_id = ? ORDER BY id ASC LIMIT 1",
            (card_id,),
        ).fetchone()
        if by_job is not None:
            return by_job
    since = (date.today() - timedelta(days=7)).isoformat()
    return conn.execute(
        """
        SELECT id, status_raw FROM applications
        WHERE employer_norm = ? AND role_norm = ?
          AND (
            COALESCE(date_applied, '') >= ?
            OR substr(COALESCE(imported_at, ''), 1, 10) >= ?
            OR substr(COALESCE(updated_at, ''), 1, 10) >= ?
          )
        ORDER BY id ASC
        LIMIT 1
        """,
        (normalise_company(employer), normalise_title(role), since, since, since),
    ).fetchone()


def _promote_to_application(conn: sqlite3.Connection, kind: str, row: sqlite3.Row, to_stage: str) -> int:
    """Create a local application row when a shortlist card is moved into an application stage."""
    if kind == "tracker":
        role, employer = str(row["role"]), str(row["employer"])
        location = str(row["location_work_pattern"] or "")
        pay = str(row["type_pay_raw"] or "")
        url = str(row["canonical_url"] or row["url"] or "")
        via = str(row["source"] or "")
    else:
        role, employer = str(row["title"]), str(row["company"])
        location = str(row["location"] or "")
        pay = str(row["salary_raw"] or "")
        url = str(row["canonical_url"] or row["url"] or "")
        via = str(row["source"] or "")
    existing = _existing_application_for_promotion(
        conn,
        kind=kind,
        card_id=int(row["id"]),
        employer=employer,
        role=role,
    )
    now = utc_now_iso()
    outcome = STAGE_TO_OUTCOME.get(to_stage, "awaiting")
    job_id = int(row["id"]) if kind == "job" else None
    if existing is not None:
        kept_status = _kept_tracker_status(
            str(existing["status_raw"] or ""),
            STAGE_LABELS.get(to_stage, to_stage),
        )
        conn.execute(
            """
            UPDATE applications
            SET outcome_category = ?, status_raw = ?, job_id = COALESCE(job_id, ?), updated_at = ?
            WHERE id = ?
            """,
            (outcome, kept_status, job_id, now, int(existing["id"])),
        )
        return int(existing["id"])
    external_key = f"kanban:{kind}:{int(row['id'])}"
    cur = conn.execute(
        """
        INSERT INTO applications (
            external_key, source_file, date_applied_raw, date_applied, role, role_norm, employer, employer_norm,
            location_work_pattern, type_pay_raw, applied_via_raw, status_raw, outcome_category, notes,
            canonical_url, job_id, imported_at, updated_at
        ) VALUES (?, 'kanban', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            external_key,
            date.today().isoformat(),
            date.today().isoformat(),
            role,
            normalise_title(role),
            employer,
            normalise_company(employer),
            location,
            pay,
            via,
            STAGE_LABELS.get(to_stage, "Applied"),
            outcome,
            "Created from Kanban board move",
            url,
            job_id,
            now,
            now,
        ),
    )
    return int(cur.lastrowid or 0)


def move_card(conn: sqlite3.Connection, kind: str, card_id: int, to_stage: str) -> dict[str, Any]:
    """Move a Kanban card locally and stage a human-approved Sheets write-back proposal."""
    if kind not in ("tracker", "job", "application"):
        raise ValueError("Unknown card kind")
    if to_stage not in STAGE_KEYS:
        raise ValueError("Unknown stage")
    now = utc_now_iso()

    if kind == "application":
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise LookupError("Application not found")
        override = str(row["kanban_stage"] or "")
        from_stage = override if override in STAGE_KEYS else application_stage(row)
        if to_stage == from_stage:
            return {"ok": True, "changed": False, "message": "Card already in that column.", "queue_id": None}
        if to_stage == "applied":
            blocked = block_reason_for_applied_move(conn, kind="application", card_id=card_id)
            if blocked:
                raise ValueError(blocked)
        if to_stage in STAGE_TO_OUTCOME:
            kept_status = _kept_tracker_status(str(row["status_raw"] or ""), STAGE_LABELS[to_stage])
            conn.execute(
                "UPDATE applications SET outcome_category = ?, status_raw = ?, kanban_stage = '', updated_at = ? WHERE id = ?",
                (STAGE_TO_OUTCOME[to_stage], kept_status, now, card_id),
            )
        else:  # shortlist or not_applying: keep outcome history, record the board column
            conn.execute(
                "UPDATE applications SET kanban_stage = ?, updated_at = ? WHERE id = ?",
                (to_stage, now, card_id),
            )
        qid = None
        wb_note = _writeback_move_note(conn, qid)
        return {
            "ok": True,
            "changed": True,
            "queue_id": qid,
            "from_stage": from_stage,
            "to_stage": to_stage,
            "message": f"Moved {row['employer']} - {row['role']} to {STAGE_LABELS[to_stage]}. {wb_note}",
        }

    table = "tracker_items" if kind == "tracker" else "jobs"
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (card_id,)).fetchone()
    if row is None:
        raise LookupError("Card not found")
    override = str(row["kanban_stage"] or "")
    if kind == "tracker":
        from_stage = (
            override
            if override in STAGE_KEYS
            else ("shortlist" if row["list_type"] == "shortlist" else "not_applying")
        )
        label = f"{row['employer']} - {row['role']}"
    else:
        from_stage = override if override in STAGE_KEYS else "shortlist"
        label = f"{row['company']} - {row['title']}"
    if to_stage == from_stage:
        return {"ok": True, "changed": False, "message": "Card already in that column.", "queue_id": None}

    if to_stage == "applied" or (kind != "application" and to_stage in STAGE_TO_OUTCOME):
        blocked = block_reason_for_applied_move(conn, kind=kind, card_id=card_id)
        if blocked:
            raise ValueError(blocked)

    app_id: int | None = None
    if to_stage in STAGE_TO_OUTCOME:
        app_id = _promote_to_application(conn, kind, row, to_stage)
        job_id_for_cv = (
            card_id
            if kind == "job"
            else matched_job_id_for_application(
                conn,
                {
                    "employer": row["employer"] if kind == "tracker" else row["company"],
                    "role": row["role"] if kind == "tracker" else row["title"],
                    "role_norm": row["role_norm"] if kind == "tracker" else row["title_norm"],
                    "canonical_url": row["canonical_url"] or row["url"],
                    "cv_filename": "",
                    "job_id": None,
                },
            )
        )
        attach_cv_filename_to_new_application(conn, app_id, job_id_for_cv if kind == "job" else job_id_for_cv)
        conn.execute(
            f"UPDATE {table} SET kanban_stage = 'hidden', updated_at = ? WHERE id = ?"
            if kind == "tracker"
            else f"UPDATE {table} SET kanban_stage = 'hidden' WHERE id = ?",
            (now, card_id) if kind == "tracker" else (card_id,),
        )
        qid = None
    else:
        if kind == "tracker":
            list_type = "shortlist" if to_stage == "shortlist" else "not_applying"
            conn.execute(
                "UPDATE tracker_items SET kanban_stage = ?, list_type = ?, updated_at = ? WHERE id = ?",
                (to_stage, list_type, now, card_id),
            )
        else:
            user_status = "shortlisted" if to_stage == "shortlist" else "dismissed"
            conn.execute(
                "UPDATE jobs SET kanban_stage = ?, user_status = ? WHERE id = ?",
                (to_stage, user_status, card_id),
            )
        # Kanban moves stay local. Jobs with no tracker row never stage a Sheets write-back.
        qid = None
    return {
        "ok": True,
        "changed": True,
        "queue_id": qid,
        "application_id": app_id,
        "from_stage": from_stage,
        "to_stage": to_stage,
        "message": f"Moved {label} to {STAGE_LABELS[to_stage]}. {_writeback_move_note(conn, qid)}",
    }


def _writeback_move_note(conn: sqlite3.Connection, queue_id: int | None) -> str:
    if not queue_id:
        return "No Sheets write-back was staged."
    row = conn.execute("SELECT status FROM sheet_writeback_queue WHERE id = ?", (queue_id,)).fetchone()
    if row is not None and str(row["status"]) == "superseded":
        return (
            f"Sheets write-back #{queue_id} marked superseded because the tracker already has a matching row."
        )
    return f"Sheets write-back #{queue_id} staged for your approval."
