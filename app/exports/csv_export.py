"""Applications tracker CSV export matching the tracker schema and column order."""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings

APPLICATIONS_CSV_COLUMNS: tuple[str, ...] = (
    "#",
    "date_applied",
    "role",
    "employer",
    "location_work_pattern",
    "type_pay",
    "applied_via",
    "reference",
    "status",
    "notes",
)


def export_applications_csv_text(conn: sqlite3.Connection) -> str:
    """Serialise all tracked applications as UTF-8 CSV in the exact the assistant schema, preserving raw values."""
    rows = conn.execute(
        """
        SELECT hunt_number, date_applied_raw, date_applied, role, employer,
               location_work_pattern, type_pay_raw, applied_via_raw,
               reference, status_raw, notes
        FROM applications
        ORDER BY id ASC
        """
    ).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(APPLICATIONS_CSV_COLUMNS)
    for r in rows:
        writer.writerow(
            [
                r["hunt_number"] or "",
                r["date_applied_raw"] or r["date_applied"] or "",
                r["role"] or "",
                r["employer"] or "",
                r["location_work_pattern"] or "",
                r["type_pay_raw"] or "",
                r["applied_via_raw"] or "",
                r["reference"] or "",
                r["status_raw"] or "",
                r["notes"] or "",
            ]
        )
    return buf.getvalue()


def write_applications_csv(
    conn: sqlite3.Connection,
    output_path: Path | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Write applications CSV to disk (UTF-8) and return path and row count."""
    s = settings or get_settings()
    csv_text = export_applications_csv_text(conn)
    row_count = int(conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0])

    if output_path is None:
        s.exports_dir.mkdir(parents=True, exist_ok=True)
        out = s.exports_dir / f"applications-export-{date.today().isoformat()}.csv"
    else:
        out = output_path
        out.parent.mkdir(parents=True, exist_ok=True)

    out.write_text(csv_text, encoding="utf-8", newline="")
    return {
        "ok": True,
        "csv_path": str(out),
        "rows_exported": row_count,
        "columns": list(APPLICATIONS_CSV_COLUMNS),
    }
