"""Google Sheets tracker connector (read-only pull + staged human-approved write-back queue)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.config import Settings, get_settings
from app.db import utc_now_iso
from app.engine.importer import import_applications_rows, import_tracker_list_rows
from app.engine.normalize import normalise_company, normalise_title
from app.engine.resolver import canonicalise_url
from app.integrations.google_auth import SHEETS_READONLY, SHEETS_WRITE, get_bearer_token

TAB_APPLIED = "Applied (awaiting reply)"
TAB_IN_PROGRESS = "In progress"
TAB_REJECTED = "Rejected"
TAB_SHORTLIST = "Shortlist"
TAB_NOT_APPLYING = "Not Applying"
TAB_SUMMARY = "Summary"

APPLICATION_TABS: tuple[tuple[str, str], ...] = (
    (TAB_APPLIED, "awaiting"),
    (TAB_IN_PROGRESS, "in_progress"),
    (TAB_REJECTED, "rejected"),
)

TRACKER_LIST_TABS: tuple[tuple[str, str], ...] = (
    (TAB_SHORTLIST, "shortlist"),
    (TAB_NOT_APPLYING, "not_applying"),
)

ALL_TABS: tuple[str, ...] = (
    TAB_APPLIED,
    TAB_IN_PROGRESS,
    TAB_REJECTED,
    TAB_SHORTLIST,
    TAB_NOT_APPLYING,
    TAB_SUMMARY,
)

APPLICATION_HEADERS: tuple[str, ...] = (
    "#",
    "Date applied",
    "Role",
    "Employer",
    "Location / work pattern",
    "Type / pay",
    "Applied via",
    "Reference",
    "Status",
    "Outcome date",
    "Notes",
)

SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"


class SheetsClient(Protocol):
    """Minimal Sheets API v4 client abstraction so unit tests inject fakes without network."""

    def get_values(self, range_name: str) -> list[list[str]]:
        """Read cell values for an A1 range (read-only)."""
        ...

    def update_values(self, range_name: str, values: list[list[str]]) -> dict[str, Any]:
        """Update cell values for an A1 range (write-back only, gated by explicit approval)."""
        ...

    def append_values(self, range_name: str, values: list[list[str]]) -> dict[str, Any]:
        """Append rows to a sheet tab (write-back only, gated by explicit approval)."""
        ...


class HttpSheetsClient:
    """Google Sheets API v4 client over httpx using bearer tokens from google_auth."""

    def __init__(
        self,
        spreadsheet_id: str,
        settings: Settings | None = None,
        allow_writeback: bool = False,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not spreadsheet_id.strip():
            raise ValueError("GOOGLE_SHEETS_SPREADSHEET_ID is not configured.")
        self.spreadsheet_id = spreadsheet_id.strip()
        self.settings = settings or get_settings()
        self.allow_writeback = bool(allow_writeback)
        self._http_client = http_client

    def _headers(self, write: bool = False) -> dict[str, str]:
        if write and not self.allow_writeback:
            raise PermissionError("Write-back attempted on a read-only Sheets client.")
        scope = SHEETS_WRITE if (write and self.allow_writeback) else SHEETS_READONLY
        token = get_bearer_token([scope], settings=self.settings)
        return {"Authorization": f"Bearer {token}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        write: bool = False,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{SHEETS_API_BASE}/{self.spreadsheet_id}/{path.lstrip('/')}"
        headers = self._headers(write=write)
        own = self._http_client is None
        client = self._http_client or httpx.Client(timeout=20.0)
        try:
            resp = client.request(method, url, headers=headers, params=params, json=json_body)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        finally:
            if own:
                client.close()

    def get_values(self, range_name: str) -> list[list[str]]:
        encoded = quote(range_name, safe="!:'")
        data = self._request("GET", f"values/{encoded}", write=False)
        raw_values = data.get("values", [])
        if not isinstance(raw_values, list):
            return []
        return [
            [str(cell) if cell is not None else "" for cell in row]
            for row in raw_values
            if isinstance(row, list)
        ]

    def update_values(self, range_name: str, values: list[list[str]]) -> dict[str, Any]:
        if not self.allow_writeback:
            raise PermissionError("Google Sheets write-back is disabled on this client.")
        encoded = quote(range_name, safe="!:'")
        return self._request(
            "PUT",
            f"values/{encoded}",
            write=True,
            params={"valueInputOption": "USER_ENTERED"},
            json_body={"range": range_name, "majorDimension": "ROWS", "values": values},
        )

    def append_values(self, range_name: str, values: list[list[str]]) -> dict[str, Any]:
        if not self.allow_writeback:
            raise PermissionError("Google Sheets write-back is disabled on this client.")
        encoded = quote(range_name, safe="!:'")
        return self._request(
            "POST",
            f"values/{encoded}:append",
            write=True,
            params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
            json_body={"range": range_name, "majorDimension": "ROWS", "values": values},
        )


def _format_tab_range(tab: str, a1_cells: str = "A:Z") -> str:
    escaped = tab.replace("'", "''")
    return f"'{escaped}'!{a1_cells}"


def _normalise_header(header: str) -> str:
    return " ".join(header.strip().lower().split())


def _column_letter(index_zero_based: int) -> str:
    """Convert a 0-based column index to A1 column letters (0 -> A, 25 -> Z, 26 -> AA)."""
    n = index_zero_based + 1
    letters: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def rows_from_sheet_values(
    values: Sequence[Sequence[str]],
) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Convert raw Sheets 2D array (row 1 = headers) into (headers, [(sheet_row_num, row_dict), ...])."""
    if not values:
        return ([], [])
    raw_headers = [str(h or "").strip() for h in values[0]]
    headers = [" ".join(h.split()) for h in raw_headers]
    parsed: list[tuple[int, dict[str, str]]] = []
    for offset, raw_row in enumerate(values[1:], start=2):
        cells = [str(c or "").strip() for c in raw_row]
        if not any(cells):
            continue
        row_dict: dict[str, str] = {}
        for col_idx, header in enumerate(headers):
            if not header:
                continue
            row_dict[header] = cells[col_idx] if col_idx < len(cells) else ""
        parsed.append((offset, row_dict))
    return (headers, parsed)


def parse_summary_values(values: Sequence[Sequence[str]]) -> dict[str, str]:
    """Parse the non-tabular Summary tab into key/value metadata only (never applications)."""
    meta: dict[str, str] = {}
    section = ""
    for idx, raw_row in enumerate(values):
        cells = [str(c or "").strip() for c in raw_row]
        if not any(cells):
            continue
        first = cells[0]
        second = cells[1] if len(cells) > 1 else ""
        first_low = first.lower()

        if idx == 0 and first and not second:
            meta["title"] = first
            continue
        if first_low == "last updated" and second:
            meta["last_updated"] = second
            continue
        if first_low == "source" and second:
            meta["source"] = second
            continue
        if first_low == "by tab":
            section = "by_tab"
            continue
        if first_low in (
            "by status (as recorded)",
            "applications per week (week starting monday, by date applied)",
            "notes",
        ):
            section = first_low
            continue
        if section == "by_tab":
            if first_low == "tab" and second.lower() == "rows":
                continue
            if first and second:
                meta[f"by_tab:{first}"] = second
    return meta


def _build_readonly_client(settings: Settings) -> SheetsClient:
    return HttpSheetsClient(
        spreadsheet_id=settings.google_sheets_spreadsheet_id,
        settings=settings,
        allow_writeback=False,
    )


def _build_writeback_client(settings: Settings) -> SheetsClient:
    if not settings.google_sheets_allow_writeback:
        raise PermissionError("GOOGLE_SHEETS_ALLOW_WRITEBACK must be true to construct a write-back client.")
    return HttpSheetsClient(
        spreadsheet_id=settings.google_sheets_spreadsheet_id,
        settings=settings,
        allow_writeback=True,
    )


def sync_google_sheet(
    conn: sqlite3.Connection,
    client: SheetsClient | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Pull all six tabs read-only from Google Sheets, upsert idempotently, and record provenance."""
    s = settings or get_settings()
    started = utc_now_iso()
    conn.commit()
    sheets_client = client or _build_readonly_client(s)
    fetched_tabs: dict[str, list[list[str]]] = {}
    try:
        # Fetch every tab before writing so the Sheets network wait cannot hold a SQLite lock.
        for tab_name, _source_tab in APPLICATION_TABS:
            fetched_tabs[tab_name] = sheets_client.get_values(_format_tab_range(tab_name))
        for tab_name, _list_type in TRACKER_LIST_TABS:
            fetched_tabs[tab_name] = sheets_client.get_values(_format_tab_range(tab_name))
        fetched_tabs[TAB_SUMMARY] = sheets_client.get_values(_format_tab_range(TAB_SUMMARY, "A1:F80"))
    except Exception as exc:
        finished = utc_now_iso()
        err_msg = f"Google Sheets sync failed: {type(exc).__name__}: {exc}"
        cur = conn.execute(
            """
            INSERT INTO sheet_sync_runs (started_at, finished_at, status, per_tab_counts_json, message)
            VALUES (?, ?, 'error', '{}', ?)
            """,
            (started, finished, err_msg),
        )
        return {
            "ok": False,
            "run_id": int(cur.lastrowid or 0),
            "started_at": started,
            "finished_at": finished,
            "status": "error",
            "per_tab_counts": {},
            "summary_metadata": {},
            "message": err_msg,
        }

    cur = conn.execute(
        """
        INSERT INTO sheet_sync_runs (started_at, status, per_tab_counts_json, message)
        VALUES (?, 'running', '{}', '')
        """,
        (started,),
    )
    run_id = int(cur.lastrowid or 0)

    try:
        per_tab: dict[str, dict[str, int]] = {}
        synced_at = utc_now_iso()

        # 1. Application tabs (Applied, In progress, Rejected)
        for tab_name, source_tab in APPLICATION_TABS:
            raw_values = fetched_tabs[tab_name]
            _headers, indexed_rows = rows_from_sheet_values(raw_values)
            row_dicts = [rd for _rnum, rd in indexed_rows]
            sheet_row_numbers = [rnum for rnum, _rd in indexed_rows]

            conn.execute("DELETE FROM sheet_row_index WHERE tab = ?", (tab_name,))

            def _record_app_row(
                idx: int,
                app_id: int,
                hunt_number: str,
                _tab: str = tab_name,
                _nums: list[int] = sheet_row_numbers,
            ) -> None:
                if idx < len(_nums) and app_id > 0:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO sheet_row_index (
                            tab, row_number, application_id, tracker_item_id, hunt_number, synced_at
                        ) VALUES (?, ?, ?, NULL, ?, ?)
                        """,
                        (_tab, _nums[idx], app_id, hunt_number, synced_at),
                    )

            stats = import_applications_rows(
                conn,
                row_dicts,
                source_name=f"gsheet:{tab_name}",
                source_tab=source_tab,
                enrich_only_match=False,
                row_callback=_record_app_row,
            )
            per_tab[tab_name] = stats

        # 2. Tracker list tabs (Shortlist, Not Applying)
        for tab_name, list_type in TRACKER_LIST_TABS:
            raw_values = fetched_tabs[tab_name]
            _headers, indexed_rows = rows_from_sheet_values(raw_values)
            row_dicts = [rd for _rnum, rd in indexed_rows]
            sheet_row_numbers = [rnum for rnum, _rd in indexed_rows]

            conn.execute("DELETE FROM sheet_row_index WHERE tab = ?", (tab_name,))

            def _record_tracker_row(
                idx: int,
                item_id: int,
                hunt_number: str,
                _tab: str = tab_name,
                _nums: list[int] = sheet_row_numbers,
            ) -> None:
                if idx < len(_nums) and item_id > 0:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO sheet_row_index (
                            tab, row_number, application_id, tracker_item_id, hunt_number, synced_at
                        ) VALUES (?, ?, NULL, ?, ?, ?)
                        """,
                        (_tab, _nums[idx], item_id, hunt_number, synced_at),
                    )

            stats = import_tracker_list_rows(
                conn,
                row_dicts,
                list_type=list_type,
                row_callback=_record_tracker_row,
            )
            per_tab[tab_name] = stats

        # 3. Summary tab (metadata only, never applications)
        summary_values = fetched_tabs[TAB_SUMMARY]
        summary_meta = parse_summary_values(summary_values)
        for k, v in summary_meta.items():
            conn.execute(
                """
                INSERT OR REPLACE INTO sheet_summary (key, value, synced_at)
                VALUES (?, ?, ?)
                """,
                (k, v, synced_at),
            )
        per_tab[TAB_SUMMARY] = {"metadata_keys": len(summary_meta)}

        total_inserted = sum(v.get("inserted", 0) for k, v in per_tab.items() if k != TAB_SUMMARY)
        total_updated = sum(v.get("updated", 0) for k, v in per_tab.items() if k != TAB_SUMMARY)
        msg = f"Tracker sync finished: {total_inserted} new, {total_updated} updated."
        finished = utc_now_iso()
        conn.execute(
            """
            UPDATE sheet_sync_runs
            SET finished_at = ?, status = 'ok', per_tab_counts_json = ?, message = ?
            WHERE id = ?
            """,
            (finished, json.dumps(per_tab), msg, run_id),
        )
        return {
            "ok": True,
            "run_id": run_id,
            "started_at": started,
            "finished_at": finished,
            "status": "ok",
            "per_tab_counts": per_tab,
            "summary_metadata": summary_meta,
            "message": msg,
        }
    except Exception as exc:
        finished = utc_now_iso()
        err_msg = f"Google Sheets sync failed: {type(exc).__name__}: {exc}"
        conn.execute(
            """
            UPDATE sheet_sync_runs
            SET finished_at = ?, status = 'error', message = ?
            WHERE id = ?
            """,
            (finished, err_msg, run_id),
        )
        return {
            "ok": False,
            "run_id": run_id,
            "started_at": started,
            "finished_at": finished,
            "status": "error",
            "per_tab_counts": {},
            "summary_metadata": {},
            "message": err_msg,
        }


def _find_sheet_index_for_application(
    conn: sqlite3.Connection,
    application_id: int,
) -> sqlite3.Row | None:
    row = conn.execute(
        """
        SELECT * FROM sheet_row_index
        WHERE application_id = ?
        ORDER BY synced_at DESC, id DESC
        LIMIT 1
        """,
        (application_id,),
    ).fetchone()
    return row if isinstance(row, sqlite3.Row) else None


def tracker_already_has_matching_row(
    conn: sqlite3.Connection,
    *,
    employer: str,
    role: str,
    url: str = "",
    application_id: int | None = None,
) -> bool:
    """True when local tracker/application data from sync already has this employer+role or URL."""
    employer_norm = normalise_company(employer)
    role_norm = normalise_title(role)
    canon = canonicalise_url(url) if url else ""
    if application_id is not None:
        idx = _find_sheet_index_for_application(conn, application_id)
        if idx is not None:
            return True
        app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
        if app_row is not None:
            source = str(app_row["source_file"] or "")
            if source.startswith("gsheet:") or source.endswith(".csv") or "applications-log" in source:
                return True
            if not employer_norm:
                employer_norm = str(app_row["employer_norm"] or "")
            if not role_norm:
                role_norm = str(app_row["role_norm"] or "")
            if not canon:
                canon = str(app_row["canonical_url"] or "")
    if employer_norm and role_norm:
        other_app = conn.execute(
            """
            SELECT id FROM applications
            WHERE employer_norm = ? AND role_norm = ?
              AND (? IS NULL OR id != ?)
            LIMIT 1
            """,
            (employer_norm, role_norm, application_id, application_id),
        ).fetchone()
        if other_app is not None:
            return True
        tracker = conn.execute(
            """
            SELECT id FROM tracker_items
            WHERE employer_norm = ? AND role_norm = ?
            LIMIT 1
            """,
            (employer_norm, role_norm),
        ).fetchone()
        if tracker is not None:
            return True
    if canon:
        app_url = conn.execute(
            """
            SELECT id FROM applications
            WHERE canonical_url = ? AND (? IS NULL OR id != ?)
            LIMIT 1
            """,
            (canon, application_id, application_id),
        ).fetchone()
        if app_url is not None:
            return True
        tracker_url = conn.execute(
            "SELECT id FROM tracker_items WHERE canonical_url = ? OR url = ? LIMIT 1",
            (canon, canon),
        ).fetchone()
        if tracker_url is not None:
            return True
    return False


def _insert_writeback(
    conn: sqlite3.Connection,
    *,
    kind: str,
    application_id: int | None,
    target_tab: str,
    payload: dict[str, Any],
    superseded: bool,
) -> int:
    status = "superseded" if superseded else "pending"
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO sheet_writeback_queue (
            kind, application_id, target_tab, payload_json, status, created_at, resolved_at, result_message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            kind,
            application_id,
            target_tab,
            json.dumps(payload),
            status,
            now,
            now if superseded else None,
            "Superseded: the tracker already has a matching row." if superseded else "",
        ),
    )
    return int(cur.lastrowid or 0)


def queue_status_update(
    conn: sqlite3.Connection,
    application_id: int,
    new_status: str,
    outcome_date: str | None = None,
    notes: str | None = None,
    target_tab: str | None = None,
) -> int:
    """Enqueue a pending local write-back for an application status update (never writes to Sheets)."""
    app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if app_row is None:
        raise ValueError(f"Application {application_id} not found.")

    idx_row = _find_sheet_index_for_application(conn, application_id)
    source_tab = str(idx_row["tab"]) if idx_row is not None else TAB_APPLIED
    row_number = int(idx_row["row_number"]) if idx_row is not None else None
    resolved_target = (target_tab or source_tab).strip()
    kind = "move_tab" if (target_tab and target_tab.strip() != source_tab) else "status_update"

    payload: dict[str, Any] = {
        "source_tab": source_tab,
        "row_number": row_number,
        "hunt_number": str(app_row["hunt_number"] or ""),
        "role": str(app_row["role"] or ""),
        "employer": str(app_row["employer"] or ""),
        "proposed_status": new_status.strip(),
        "proposed_outcome_date": (outcome_date or "").strip(),
        "proposed_notes": notes.strip() if notes is not None else None,
    }
    # Status updates change an existing tracker row. Duplicate-row risk is on new_application inserts.
    return _insert_writeback(
        conn,
        kind=kind,
        application_id=application_id,
        target_tab=resolved_target,
        payload=payload,
        superseded=False,
    )


def queue_new_application(
    conn: sqlite3.Connection,
    application_id: int,
    target_tab: str = TAB_APPLIED,
) -> int:
    """Enqueue a pending local write-back to append a new application row (never writes to Sheets)."""
    app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if app_row is None:
        raise ValueError(f"Application {application_id} not found.")

    proposed_fields = {
        "#": str(app_row["hunt_number"] or ""),
        "Date applied": str(app_row["date_applied"] or app_row["date_applied_raw"] or ""),
        "Role": str(app_row["role"] or ""),
        "Employer": str(app_row["employer"] or ""),
        "Location / work pattern": str(app_row["location_work_pattern"] or ""),
        "Type / pay": str(app_row["type_pay_raw"] or ""),
        "Applied via": str(app_row["applied_via_raw"] or ""),
        "Reference": str(app_row["reference"] or ""),
        "Status": str(app_row["status_raw"] or app_row["outcome_category"] or "Applied"),
        "Outcome date": str(app_row["outcome_date"] or ""),
        "Notes": str(app_row["notes"] or ""),
    }
    payload: dict[str, Any] = {
        "hunt_number": proposed_fields["#"],
        "role": proposed_fields["Role"],
        "employer": proposed_fields["Employer"],
        "proposed_fields": proposed_fields,
    }
    superseded = tracker_already_has_matching_row(
        conn,
        employer=str(app_row["employer"] or ""),
        role=str(app_row["role"] or ""),
        url=str(app_row["canonical_url"] or ""),
        application_id=application_id,
    )
    if superseded:
        payload["note"] = "Tracker already has a matching row. Write-back superseded and not applied."
    return _insert_writeback(
        conn,
        kind="new_application",
        application_id=application_id,
        target_tab=target_tab,
        payload=payload,
        superseded=superseded,
    )


def list_writeback_queue(
    conn: sqlite3.Connection,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List staged write-back queue items."""
    if status:
        rows = conn.execute(
            "SELECT * FROM sheet_writeback_queue WHERE status = ? ORDER BY id DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM sheet_writeback_queue
            ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        try:
            item["payload"] = json.loads(item.get("payload_json") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        items.append(item)
    return items


def _find_header_index(headers: Sequence[str], *candidates: str) -> int | None:
    norm_headers = [_normalise_header(h) for h in headers]
    for cand in candidates:
        nc = _normalise_header(cand)
        if nc in norm_headers:
            return norm_headers.index(nc)
    return None


def _row_at_number(values: Sequence[Sequence[str]], row_number: int, width: int) -> list[str]:
    if row_number < 1 or row_number > len(values):
        return [""] * width
    row = [str(c or "") for c in values[row_number - 1]]
    if len(row) < width:
        row.extend([""] * (width - len(row)))
    return row[:width]


def preview_writeback(
    conn: sqlite3.Connection,
    queue_id: int,
    client: SheetsClient | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Perform a strictly read-only dry-run diff against the current Google Sheet.

    Saves a snapshot of the inspected sheet row in payload_json so approve_and_apply_writeback
    can enforce optimistic concurrency. NEVER calls any write method.
    """
    s = settings or get_settings()
    row = conn.execute("SELECT * FROM sheet_writeback_queue WHERE id = ?", (queue_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": f"Write-back item #{queue_id} not found."}
    if str(row["status"]) == "superseded":
        return {
            "ok": False,
            "status": "superseded",
            "message": f"Write-back #{queue_id} was superseded because the tracker already has a matching row.",
        }

    payload = json.loads(row["payload_json"] or "{}")
    kind = str(row["kind"])
    target_tab = str(row["target_tab"] or TAB_APPLIED)
    sheets_client = client or _build_readonly_client(s)

    if kind == "new_application":
        values = sheets_client.get_values(_format_tab_range(target_tab))
        headers = [str(h or "").strip() for h in values[0]] if values else list(APPLICATION_HEADERS)
        proposed_fields: dict[str, str] = dict(payload.get("proposed_fields") or {})
        changes: list[dict[str, Any]] = []
        proposed_row: list[str] = []
        for idx, hdr in enumerate(headers):
            proposed_val = ""
            for k, v in proposed_fields.items():
                if _normalise_header(k) == _normalise_header(hdr):
                    proposed_val = str(v)
                    break
            proposed_row.append(proposed_val)
            changes.append(
                {
                    "tab": target_tab,
                    "row_number": len(values) + 1,
                    "column": _column_letter(idx),
                    "header": hdr,
                    "current_value": "",
                    "proposed_value": proposed_val,
                }
            )
        payload["preview_snapshot"] = {
            "tab": target_tab,
            "row_count": len(values),
            "headers": headers,
        }
        payload["previewed_at"] = utc_now_iso()
        conn.execute(
            "UPDATE sheet_writeback_queue SET payload_json = ? WHERE id = ?",
            (json.dumps(payload), queue_id),
        )
        return {
            "ok": True,
            "queue_id": queue_id,
            "kind": kind,
            "status": str(row["status"]),
            "tab": target_tab,
            "row_number": len(values) + 1,
            "changes": changes,
            "proposed_row": proposed_row,
            "message": f"Dry-run preview ready: append new row at {target_tab} row {len(values) + 1}.",
        }

    # status_update or move_tab
    source_tab = str(payload.get("source_tab") or target_tab)
    row_number = payload.get("row_number")
    if not isinstance(row_number, int) or row_number < 2:
        return {
            "ok": False,
            "queue_id": queue_id,
            "message": f"No sheet row index recorded for write-back #{queue_id}. Run a Google Sheets sync first.",
        }

    values = sheets_client.get_values(_format_tab_range(source_tab))
    if not values or row_number > len(values):
        return {
            "ok": False,
            "queue_id": queue_id,
            "message": f"Row {row_number} does not exist on tab '{source_tab}'.",
        }

    headers = [str(h or "").strip() for h in values[0]]
    current_row = _row_at_number(values, row_number, len(headers))
    proposed_row = list(current_row)
    changes = []

    status_col = _find_header_index(headers, "Status")
    if status_col is not None and payload.get("proposed_status"):
        proposed_row[status_col] = str(payload["proposed_status"])
        changes.append(
            {
                "tab": source_tab,
                "row_number": row_number,
                "column": _column_letter(status_col),
                "header": headers[status_col],
                "current_value": current_row[status_col],
                "proposed_value": proposed_row[status_col],
            }
        )

    outcome_col = _find_header_index(headers, "Outcome date", "outcome_date")
    if outcome_col is not None and payload.get("proposed_outcome_date"):
        proposed_row[outcome_col] = str(payload["proposed_outcome_date"])
        changes.append(
            {
                "tab": source_tab,
                "row_number": row_number,
                "column": _column_letter(outcome_col),
                "header": headers[outcome_col],
                "current_value": current_row[outcome_col],
                "proposed_value": proposed_row[outcome_col],
            }
        )

    notes_col = _find_header_index(headers, "Notes")
    if notes_col is not None and payload.get("proposed_notes") is not None:
        proposed_row[notes_col] = str(payload["proposed_notes"])
        changes.append(
            {
                "tab": source_tab,
                "row_number": row_number,
                "column": _column_letter(notes_col),
                "header": headers[notes_col],
                "current_value": current_row[notes_col],
                "proposed_value": proposed_row[notes_col],
            }
        )

    if kind == "move_tab" and target_tab != source_tab:
        changes.append(
            {
                "tab": target_tab,
                "row_number": "append",
                "column": "A",
                "header": "Move target tab",
                "current_value": source_tab,
                "proposed_value": target_tab,
            }
        )

    payload["preview_snapshot"] = {
        "tab": source_tab,
        "row_number": row_number,
        "headers": headers,
        "row_values": current_row,
    }
    payload["previewed_at"] = utc_now_iso()
    conn.execute(
        "UPDATE sheet_writeback_queue SET payload_json = ? WHERE id = ?",
        (json.dumps(payload), queue_id),
    )

    return {
        "ok": True,
        "queue_id": queue_id,
        "kind": kind,
        "status": str(row["status"]),
        "tab": source_tab,
        "target_tab": target_tab,
        "row_number": row_number,
        "changes": changes,
        "current_row": current_row,
        "proposed_row": proposed_row,
        "message": f"Dry-run preview ready for {source_tab} row {row_number} ({len(changes)} change(s)).",
    }


def approve_and_apply_writeback(
    conn: sqlite3.Connection,
    queue_id: int,
    confirm: bool = False,
    client: SheetsClient | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Explicitly apply a previewed write-back to Google Sheets with optimistic concurrency.

    Refuses unless GOOGLE_SHEETS_ALLOW_WRITEBACK=true AND confirm=True.
    Re-reads the live row before writing and aborts if the sheet changed since preview.
    """
    s = settings or get_settings()
    if not s.google_sheets_allow_writeback:
        return {
            "ok": False,
            "status": "refused",
            "message": "Write-back refused: GOOGLE_SHEETS_ALLOW_WRITEBACK is false.",
        }
    if not confirm:
        return {
            "ok": False,
            "status": "refused",
            "message": "Write-back refused: explicit confirmation (--confirm / confirm=true) is required.",
        }

    row = conn.execute("SELECT * FROM sheet_writeback_queue WHERE id = ?", (queue_id,)).fetchone()
    if row is None:
        return {"ok": False, "status": "not_found", "message": f"Write-back item #{queue_id} not found."}
    if row["status"] not in ("pending", "approved"):
        return {
            "ok": False,
            "status": str(row["status"]),
            "message": f"Write-back item #{queue_id} is already '{row['status']}'.",
        }

    payload = json.loads(row["payload_json"] or "{}")
    snapshot = payload.get("preview_snapshot")
    if not isinstance(snapshot, dict):
        return {
            "ok": False,
            "status": "preview_required",
            "message": f"Run preview_writeback for #{queue_id} before applying (required for concurrency check).",
        }

    kind = str(row["kind"])
    target_tab = str(row["target_tab"] or TAB_APPLIED)
    sheets_client = client or _build_writeback_client(s)
    now = utc_now_iso()

    if kind == "new_application":
        live_values = sheets_client.get_values(_format_tab_range(target_tab))
        expected_count = int(snapshot.get("row_count", -1))
        if len(live_values) != expected_count:
            msg = (
                f"Aborted write-back #{queue_id}: tab '{target_tab}' changed since preview "
                f"(expected {expected_count} rows, found {len(live_values)})."
            )
            conn.execute(
                "UPDATE sheet_writeback_queue SET status = 'failed', resolved_at = ?, result_message = ? WHERE id = ?",
                (now, msg, queue_id),
            )
            return {"ok": False, "status": "conflict", "message": msg}

        headers = list(snapshot.get("headers") or APPLICATION_HEADERS)
        proposed_fields: dict[str, str] = dict(payload.get("proposed_fields") or {})
        new_row: list[str] = []
        for hdr in headers:
            val = ""
            for k, v in proposed_fields.items():
                if _normalise_header(k) == _normalise_header(hdr):
                    val = str(v)
                    break
            new_row.append(val)

        sheets_client.append_values(_format_tab_range(target_tab), [new_row])
        msg = f"Applied new_application #{queue_id} to '{target_tab}'."
        conn.execute(
            "UPDATE sheet_writeback_queue SET status = 'applied', resolved_at = ?, result_message = ? WHERE id = ?",
            (now, msg, queue_id),
        )
        return {"ok": True, "status": "applied", "message": msg, "tab": target_tab}

    # status_update or move_tab
    source_tab = str(snapshot.get("tab") or payload.get("source_tab") or target_tab)
    row_number = int(snapshot.get("row_number") or 0)
    expected_row = list(snapshot.get("row_values") or [])
    headers = list(snapshot.get("headers") or [])

    live_values = sheets_client.get_values(_format_tab_range(source_tab))
    live_row = _row_at_number(live_values, row_number, len(headers))
    if live_row != expected_row:
        msg = (
            f"Aborted write-back #{queue_id}: '{source_tab}' row {row_number} changed in Google Sheets "
            "since preview (optimistic concurrency check failed)."
        )
        conn.execute(
            "UPDATE sheet_writeback_queue SET status = 'failed', resolved_at = ?, result_message = ? WHERE id = ?",
            (now, msg, queue_id),
        )
        return {"ok": False, "status": "conflict", "message": msg}

    updated_row = list(live_row)
    status_col = _find_header_index(headers, "Status")
    if status_col is not None and payload.get("proposed_status"):
        updated_row[status_col] = str(payload["proposed_status"])
    outcome_col = _find_header_index(headers, "Outcome date", "outcome_date")
    if outcome_col is not None and payload.get("proposed_outcome_date"):
        updated_row[outcome_col] = str(payload["proposed_outcome_date"])
    notes_col = _find_header_index(headers, "Notes")
    if notes_col is not None and payload.get("proposed_notes") is not None:
        updated_row[notes_col] = str(payload["proposed_notes"])

    end_col = _column_letter(max(0, len(headers) - 1))
    row_range = _format_tab_range(source_tab, f"A{row_number}:{end_col}{row_number}")

    if kind == "move_tab" and target_tab != source_tab:
        sheets_client.append_values(_format_tab_range(target_tab), [updated_row])
        marker_row = list(updated_row)
        if notes_col is not None:
            existing_note = marker_row[notes_col].strip()
            marker = f"Moved to {target_tab} ({now[:10]})"
            marker_row[notes_col] = f"{existing_note} | {marker}".strip(" |")
        sheets_client.update_values(row_range, [marker_row])
        msg = f"Applied move_tab #{queue_id}: appended to '{target_tab}' and noted move on '{source_tab}' row {row_number}."
    else:
        sheets_client.update_values(row_range, [updated_row])
        msg = f"Applied status_update #{queue_id} to '{source_tab}' row {row_number}."

    conn.execute(
        "UPDATE sheet_writeback_queue SET status = 'applied', resolved_at = ?, result_message = ? WHERE id = ?",
        (now, msg, queue_id),
    )
    return {"ok": True, "status": "applied", "message": msg, "tab": target_tab, "row_number": row_number}


def cancel_writeback(
    conn: sqlite3.Connection,
    queue_id: int,
    reason: str = "",
) -> dict[str, Any]:
    """Cancel a pending write-back item locally without contacting Google Sheets."""
    row = conn.execute("SELECT id, status FROM sheet_writeback_queue WHERE id = ?", (queue_id,)).fetchone()
    if row is None:
        return {"ok": False, "status": "not_found", "message": f"Write-back item #{queue_id} not found."}
    if row["status"] in ("applied", "cancelled"):
        return {
            "ok": False,
            "status": str(row["status"]),
            "message": f"Write-back item #{queue_id} is already '{row['status']}'.",
        }
    msg = reason.strip() or "Cancelled by user."
    conn.execute(
        "UPDATE sheet_writeback_queue SET status = 'cancelled', resolved_at = ?, result_message = ? WHERE id = ?",
        (utc_now_iso(), msg, queue_id),
    )
    return {"ok": True, "status": "cancelled", "message": f"Cancelled write-back #{queue_id}."}


def get_latest_sheets_status(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Return latest Google Sheets sync run, per-tab counts, summary metadata, queue, and credential status."""
    s = settings or get_settings()
    last_run_row = conn.execute("SELECT * FROM sheet_sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    last_run: dict[str, Any] | None = None
    per_tab_counts: dict[str, Any] = {}
    if last_run_row is not None:
        last_run = dict(last_run_row)
        try:
            per_tab_counts = json.loads(last_run.get("per_tab_counts_json") or "{}")
        except json.JSONDecodeError:
            per_tab_counts = {}

    summary_rows = conn.execute("SELECT key, value, synced_at FROM sheet_summary ORDER BY key").fetchall()
    summary_meta = {str(r["key"]): str(r["value"]) for r in summary_rows}
    queue = list_writeback_queue(conn, limit=30)

    return {
        "credentials": s.google_credentials_status(),
        "last_run": last_run,
        "per_tab_counts": per_tab_counts,
        "summary_metadata": summary_meta,
        "writeback_queue": queue,
    }
