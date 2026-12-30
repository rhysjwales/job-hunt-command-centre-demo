"""Idempotent, strictly read-only CSV importer for Alex's applications log and seed sheet tabs."""

from __future__ import annotations

import csv
import hashlib
import re
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

from app.config import Settings, get_settings
from app.db import utc_now_iso
from app.engine.normalize import (
    classify_role_family,
    detect_work_mode,
    extract_first_url,
    normalise_company,
    normalise_location,
    normalise_source_board,
    normalise_title,
    parse_flexible_date,
    parse_salary_text,
)
from app.engine.outcomes import extract_outcome_date, normalise_outcome
from app.engine.resolver import canonicalise_url


def _make_external_key(parts: list[str]) -> str:
    payload = "|".join(p.strip().lower() for p in parts)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]


def _normalise_header_key(key: str) -> str:
    return " ".join(key.strip().lower().split())


def _get_field(row: dict[str, str], *names: str) -> str:
    lowered = {
        _normalise_header_key(k): (v or "").strip() for k, v in row.items() if k is not None and k.strip()
    }
    for name in names:
        val = lowered.get(_normalise_header_key(name), "")
        if val:
            return val
    return ""


def _read_csv_readonly(path: Path) -> list[dict[str, str]]:
    """Open CSV strictly read-only ('r'). Never modifies source files."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return [dict(r) for r in reader if any((v or "").strip() for v in r.values())]


def import_applications_rows(
    conn: sqlite3.Connection,
    rows: Sequence[dict[str, str]],
    source_name: str = "applications_rows",
    source_tab: str = "applications_log",
    enrich_only_match: bool = False,
    row_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, int]:
    """Import application row dicts idempotently. Never crashes on quirky dates, duplicate #, or pay formats."""
    stats = {"rows_read": len(rows), "inserted": 0, "updated": 0, "skipped": 0}
    now = utc_now_iso()

    for idx, row in enumerate(rows):
        hunt_number = _get_field(row, "#", "number", "id")
        role = _get_field(row, "role", "job title", "title")
        employer = _get_field(row, "employer", "company", "employer / agency")
        if not role and not employer:
            stats["skipped"] += 1
            continue

        date_raw = _get_field(row, "date_applied", "date applied")
        location_raw = _get_field(row, "location_work_pattern", "location / work pattern", "location")
        type_pay_raw = _get_field(row, "type_pay", "type / pay", "salary")
        applied_via_raw = _get_field(row, "applied_via", "applied via", "source")
        reference = _get_field(row, "reference", "ref")
        status_raw = _get_field(row, "status")
        outcome_date_col = _get_field(row, "outcome date", "outcome_date")
        notes = _get_field(row, "notes")

        parsed_date = parse_flexible_date(date_raw)
        parsed_pay = parse_salary_text(type_pay_raw)
        role_norm = normalise_title(role)
        employer_norm = normalise_company(employer)
        location_norm = normalise_location(location_raw)
        work_mode = detect_work_mode(location_raw, notes)
        source_board = normalise_source_board(applied_via_raw)
        outcome_cat = normalise_outcome(status_raw, source_tab=source_tab)
        outcome_date = extract_outcome_date(status_raw, outcome_date_col)
        role_family = classify_role_family(role, notes)
        url_in_notes = extract_first_url(notes)
        canon_url = canonicalise_url(url_in_notes) if url_in_notes else ""

        # Deterministic key handles duplicate hunt numbers (e.g. two rows with #36)
        ext_key = _make_external_key(
            [hunt_number or str(idx), role_norm, employer_norm, parsed_date.iso or date_raw]
        )

        # Try exact external_key match first, then fallback to (hunt_number, role_norm, employer_norm) for gsheet enrichment
        existing = conn.execute(
            "SELECT id, outcome_date, canonical_url, notes, status_raw FROM applications WHERE external_key = ?",
            (ext_key,),
        ).fetchone()
        if existing is None and hunt_number:
            existing = conn.execute(
                """
                SELECT id, outcome_date, canonical_url, notes, status_raw
                FROM applications
                WHERE hunt_number = ? AND role_norm = ? AND employer_norm = ?
                """,
                (hunt_number, role_norm, employer_norm),
            ).fetchone()
        if existing is None and source_name.startswith("gsheet:"):
            existing = _match_sheet_application(conn, hunt_number, role, role_norm, employer, notes)
        if existing is None and enrich_only_match and hunt_number:
            # Fallback to unique hunt_number match when wording differs slightly between sheet tabs
            candidates = conn.execute(
                """
                SELECT id, outcome_date, canonical_url, notes, status_raw
                FROM applications
                WHERE hunt_number = ?
                """,
                (hunt_number,),
            ).fetchall()
            if len(candidates) == 1:
                existing = candidates[0]

        if existing is not None:
            # Enrich outcome_date, canonical_url, or fresher status/notes if missing
            merged_outcome_date = existing["outcome_date"] or outcome_date
            merged_url = existing["canonical_url"] or canon_url
            if source_name.startswith("gsheet:") and notes:
                merged_notes = notes
            elif source_name.startswith("gsheet:"):
                merged_notes = existing["notes"] or notes
            else:
                merged_notes = notes if len(notes) > len(existing["notes"] or "") else existing["notes"]
            conn.execute(
                """
                UPDATE applications
                SET date_applied_raw = CASE WHEN ? != '' AND NOT (? != '' AND date_applied_raw IS NOT NULL AND date_applied_raw != '' AND ? = 1) THEN ? ELSE date_applied_raw END,
                    date_applied = COALESCE(?, date_applied),
                    date_uncertain = ?,
                    role = ?,
                    role_norm = ?,
                    employer = ?,
                    employer_norm = ?,
                    location_work_pattern = ?,
                    location_norm = ?,
                    work_mode = ?,
                    type_pay_raw = ?,
                    employment_type = ?,
                    salary_min = ?,
                    salary_max = ?,
                    salary_period = ?,
                    salary_currency = ?,
                    ir35_status = ?,
                    applied_via_raw = ?,
                    source_board = ?,
                    reference = CASE WHEN ? != '' THEN ? ELSE reference END,
                    status_raw = CASE WHEN ? != '' THEN ? ELSE status_raw END,
                    outcome_category = ?,
                    outcome_date = ?,
                    role_family = ?,
                    notes = ?,
                    canonical_url = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    date_raw,
                    date_raw,
                    int(enrich_only_match),
                    date_raw,
                    parsed_date.iso,
                    int(parsed_date.uncertain),
                    role,
                    role_norm,
                    employer,
                    employer_norm,
                    location_raw,
                    location_norm,
                    work_mode,
                    type_pay_raw,
                    parsed_pay.employment_type,
                    parsed_pay.min_amount,
                    parsed_pay.max_amount,
                    parsed_pay.period,
                    parsed_pay.currency,
                    parsed_pay.ir35_status,
                    applied_via_raw,
                    source_board,
                    reference,
                    reference,
                    status_raw,
                    status_raw,
                    outcome_cat,
                    merged_outcome_date,
                    role_family,
                    merged_notes,
                    merged_url,
                    now,
                    existing["id"],
                ),
            )
            stats["updated"] += 1
            if source_name.startswith("gsheet:"):
                _copy_tracker_fields(
                    conn, int(existing["id"]), status_raw, str(merged_notes or ""), reference
                )
            if row_callback is not None:
                row_callback(idx, int(existing["id"]), hunt_number)
            continue

        if enrich_only_match:
            stats["skipped"] += 1
            continue

        cur = conn.execute(
            """
            INSERT INTO applications (
                external_key, source_file, hunt_number, date_applied_raw, date_applied,
                date_uncertain, role, role_norm, employer, employer_norm,
                location_work_pattern, location_norm, work_mode, type_pay_raw,
                employment_type, salary_min, salary_max, salary_period, salary_currency,
                ir35_status, applied_via_raw, source_board, reference, status_raw,
                outcome_category, outcome_date, role_family, notes, canonical_url,
                imported_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                ext_key,
                source_name,
                hunt_number,
                date_raw,
                parsed_date.iso,
                int(parsed_date.uncertain),
                role,
                role_norm,
                employer,
                employer_norm,
                location_raw,
                location_norm,
                work_mode,
                type_pay_raw,
                parsed_pay.employment_type,
                parsed_pay.min_amount,
                parsed_pay.max_amount,
                parsed_pay.period,
                parsed_pay.currency,
                parsed_pay.ir35_status,
                applied_via_raw,
                source_board,
                reference,
                status_raw,
                outcome_cat,
                outcome_date,
                role_family,
                notes,
                canon_url,
                now,
                now,
            ),
        )
        stats["inserted"] += 1
        new_id = int(cur.lastrowid or 0)
        if source_name.startswith("gsheet:") and new_id:
            _copy_tracker_fields(conn, new_id, status_raw, notes, reference)
        if row_callback is not None:
            row_callback(idx, new_id, hunt_number)

    return stats


def _employers_match(left: str, right: str) -> bool:
    a = normalise_company(left)
    b = normalise_company(right)
    if a and b and a == b:
        return True
    blob = f"{left} {right}".lower()
    return bool(a and b and (a in b or b in a))


def _match_sheet_application(
    conn: sqlite3.Connection,
    hunt_number: str,
    role: str,
    role_norm: str,
    employer: str,
    notes: str,
) -> sqlite3.Row | None:
    card = re.search(r"application card\s+(\d+)", notes or "", re.I)
    if card:
        row = conn.execute(
            """
            SELECT id, outcome_date, canonical_url, notes, status_raw
            FROM applications WHERE id = ?
            """,
            (int(card.group(1)),),
        ).fetchone()
        if row is not None:
            return row
    if hunt_number:
        rows = conn.execute(
            """
            SELECT id, outcome_date, canonical_url, notes, status_raw, employer, role
            FROM applications WHERE hunt_number = ?
            """,
            (hunt_number,),
        ).fetchall()
        if len(rows) == 1:
            return rows[0]
    candidates = conn.execute(
        """
        SELECT id, outcome_date, canonical_url, notes, status_raw, employer, role, role_norm
        FROM applications
        """
    ).fetchall()
    matches = [
        row
        for row in candidates
        if _employers_match(str(row["employer"] or ""), employer)
        and (
            str(row["role_norm"] or "") == role_norm
            or normalise_title(str(row["role"] or "")) == role_norm
            or (
                "associate application operations engineer" in str(row["role"] or "").lower()
                and "associate application operations engineer" in (role or "").lower()
            )
        )
    ]
    if len(matches) == 1:
        return matches[0]
    if matches:
        return sorted(matches, key=lambda row: int(row["id"]))[0]
    return None


def _copy_tracker_fields(
    conn: sqlite3.Connection,
    application_id: int,
    status_raw: str,
    notes: str,
    reference: str,
) -> None:
    source = conn.execute(
        "SELECT employer, role, role_norm FROM applications WHERE id = ?",
        (application_id,),
    ).fetchone()
    if source is None:
        return
    rows = conn.execute(
        "SELECT id, employer, role, role_norm, status_raw, notes, reference FROM applications"
    ).fetchall()
    for row in rows:
        if int(row["id"]) == application_id:
            continue
        same_role = str(row["role_norm"] or "") == str(source["role_norm"] or "") or (
            "associate application operations engineer" in str(row["role"] or "").lower()
            and "associate application operations engineer" in str(source["role"] or "").lower()
        )
        if not same_role or not _employers_match(str(row["employer"] or ""), str(source["employer"] or "")):
            continue
        conn.execute(
            """
            UPDATE applications
            SET status_raw = CASE WHEN ? != '' THEN ? ELSE status_raw END,
                notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                reference = CASE WHEN ? != '' THEN ? ELSE reference END,
                updated_at = ?
            WHERE id = ?
            """,
            (
                status_raw,
                status_raw,
                notes,
                notes,
                reference,
                reference,
                utc_now_iso(),
                int(row["id"]),
            ),
        )


def import_applications_csv(
    conn: sqlite3.Connection,
    csv_path: Path,
    source_tab: str = "applications_log",
    enrich_only_match: bool = False,
) -> dict[str, int]:
    """Import an applications CSV idempotently. Never crashes on quirky dates, duplicate #, or pay formats."""
    rows = _read_csv_readonly(csv_path)
    return import_applications_rows(
        conn,
        rows,
        source_name=csv_path.name,
        source_tab=source_tab,
        enrich_only_match=enrich_only_match,
    )


def import_tracker_list_rows(
    conn: sqlite3.Connection,
    rows: Sequence[dict[str, str]],
    list_type: str,
    row_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, int]:
    """Import Shortlist or Not Applying row dicts idempotently into tracker_items."""
    stats = {"rows_read": len(rows), "inserted": 0, "updated": 0, "skipped": 0}
    now = utc_now_iso()

    for idx, row in enumerate(rows):
        hunt_number = _get_field(row, "#", "number")
        role = _get_field(row, "role", "job title", "title")
        employer = _get_field(row, "employer / agency", "employer", "company")
        if not role and not employer:
            stats["skipped"] += 1
            continue

        location_raw = _get_field(row, "location / work pattern", "location")
        type_pay_raw = _get_field(row, "type / pay", "type_pay")
        source = _get_field(row, "source")
        date_found_raw = _get_field(row, "date found", "date_found")
        closing_date = _get_field(row, "closing date", "closing_date")
        priority = _get_field(row, "priority")
        url = _get_field(row, "link", "url")
        status_raw = _get_field(row, "status")
        notes = _get_field(row, "notes")

        if not url:
            url = extract_first_url(notes)
        canon_url = canonicalise_url(url) if url else ""
        role_norm = normalise_title(role)
        employer_norm = normalise_company(employer)
        location_norm = normalise_location(location_raw)
        date_found = parse_flexible_date(date_found_raw).iso

        ext_key = _make_external_key(
            [list_type, hunt_number or str(idx), role_norm, employer_norm, canon_url]
        )

        existing = conn.execute(
            "SELECT id FROM tracker_items WHERE external_key = ?",
            (ext_key,),
        ).fetchone()

        if existing is not None:
            conn.execute(
                """
                UPDATE tracker_items
                SET hunt_number = ?, role = ?, role_norm = ?, employer = ?, employer_norm = ?,
                    location_work_pattern = ?, location_norm = ?, type_pay_raw = ?,
                    source = ?, date_found = ?, closing_date = ?, priority = ?,
                    url = ?, canonical_url = ?, status_raw = ?, notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    hunt_number,
                    role,
                    role_norm,
                    employer,
                    employer_norm,
                    location_raw,
                    location_norm,
                    type_pay_raw,
                    source,
                    date_found,
                    closing_date,
                    priority,
                    url,
                    canon_url,
                    status_raw,
                    notes,
                    now,
                    existing["id"],
                ),
            )
            stats["updated"] += 1
            if row_callback is not None:
                row_callback(idx, int(existing["id"]), hunt_number)
        else:
            cur = conn.execute(
                """
                INSERT INTO tracker_items (
                    external_key, list_type, hunt_number, role, role_norm,
                    employer, employer_norm, location_work_pattern, location_norm,
                    type_pay_raw, source, date_found, closing_date, priority,
                    url, canonical_url, status_raw, notes, imported_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ext_key,
                    list_type,
                    hunt_number,
                    role,
                    role_norm,
                    employer,
                    employer_norm,
                    location_raw,
                    location_norm,
                    type_pay_raw,
                    source,
                    date_found,
                    closing_date,
                    priority,
                    url,
                    canon_url,
                    status_raw,
                    notes,
                    now,
                    now,
                ),
            )
            stats["inserted"] += 1
            if row_callback is not None:
                row_callback(idx, int(cur.lastrowid or 0), hunt_number)

    return stats


def import_tracker_list_csv(
    conn: sqlite3.Connection,
    csv_path: Path,
    list_type: str,
) -> dict[str, int]:
    """Import Shortlist or Not Applying CSV tabs idempotently into tracker_items."""
    rows = _read_csv_readonly(csv_path)
    return import_tracker_list_rows(conn, rows, list_type=list_type)


def import_all_seed_data(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
) -> dict[str, dict[str, int]]:
    """Import applications log (live read-only CSV if available, else seed snapshot) plus seed sheet tabs."""
    s = settings or get_settings()
    summary: dict[str, dict[str, int]] = {}

    # 1. Primary applications log (strictly read-only)
    primary_csv = (
        s.applications_csv
        if (s.applications_csv and s.applications_csv.exists())
        else (s.seed_dir / "applications-log-snapshot.csv")
    )
    summary["applications_log"] = import_applications_csv(conn, primary_csv, source_tab="applications_log")

    # 2. Enrich applications from Google Sheet tracker tabs (adds Outcome date and richer URLs)
    tab_files = [
        ("gsheet_applied", s.seed_dir / "gsheet-applied-awaiting-reply.csv", "awaiting"),
        ("gsheet_in_progress", s.seed_dir / "gsheet-in-progress.csv", "in_progress"),
        ("gsheet_rejected", s.seed_dir / "gsheet-rejected.csv", "rejected"),
    ]
    for label, path, tab_name in tab_files:
        if path.exists():
            summary[label] = import_applications_csv(
                conn,
                path,
                source_tab=tab_name,
                enrich_only_match=True,
            )

    # 3. Shortlist and Not Applying (essential for deduplication)
    shortlist_path = s.seed_dir / "gsheet-shortlist.csv"
    if shortlist_path.exists():
        summary["shortlist"] = import_tracker_list_csv(conn, shortlist_path, list_type="shortlist")

    not_applying_path = s.seed_dir / "gsheet-not-applying.csv"
    if not_applying_path.exists():
        summary["not_applying"] = import_tracker_list_csv(conn, not_applying_path, list_type="not_applying")

    return summary
