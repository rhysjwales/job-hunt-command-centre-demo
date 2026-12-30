"""Tailored CV checks, CV-needed flags, and the hard block before Ready to apply or Applied."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import BASE_DIR, Settings, get_settings
from app.db import utc_now_iso
from app.engine.normalize import employers_match, normalise_company, normalise_title
from app.engine.resolver import canonicalise_url
from app.exports.cv_facts import CLEARANCE_SENTENCE
from app.exports.pdf import count_pdf_pages

GENERIC_CV_MARKERS = (
    "alex-morgan-iam-cv.pdf",
    "alex-morgan-iam-cv",
    "alex_morgan_iam_cv",
)
DEMO_PROJECT_REQUIRED = "IT volunteering project at Riverdale College (fictional)"
APPLY_BLOCK_STAGES = ("applied", "in_progress", "offer", "rejected")
LEGACY_GENERIC_CV_NOTE = "legacy generic CV (sent before tailored-CV rule)"
MAX_CV_UPLOAD_BYTES = 5 * 1024 * 1024
ALLOWED_CV_SUFFIXES = {".pdf", ".docx"}
CV_ACTION_CUTOFF = datetime(2026, 12, 29, 11, 0, tzinfo=ZoneInfo("Europe/London"))
APPLIED_KANBAN_STAGES = {"applied", "in_progress", "offer", "rejected"}
OPEN_QUEUE_STATUSES = ("queued", "prepared", "paused", "ready", "needs_review")
CV_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def is_generic_cv_filename(name: str) -> bool:
    low = (name or "").strip().lower().replace("\\", "/")
    if not low:
        return False
    base = Path(low).name
    return any(marker in base or marker in low for marker in GENERIC_CV_MARKERS)


def recorded_cv_filename(value: str) -> str:
    text = (value or "").strip()
    if not text or is_generic_cv_filename(text):
        return ""
    return text


def mark_job_cv_needed(conn: sqlite3.Connection, job_id: int, reason: str) -> None:
    """Record a failed CV attempt. Keep a previously valid tailored CV if one is still on disk."""
    plain = reason.strip() or "CV needed."
    existing = job_tailored_cv(conn, job_id)
    if existing.get("ok"):
        kept = "last attempt failed, previous tailored CV kept"
        detail = plain if plain.lower().startswith("last attempt failed") else f"{kept}. {plain}"
        conn.execute(
            """
            UPDATE jobs
            SET last_cv_error = ?,
                cv_needed_reason = ?
            WHERE id = ?
            """,
            (detail, detail, job_id),
        )
        return
    conn.execute(
        """
        UPDATE jobs
        SET cv_status = 'needed',
            cv_needed_reason = ?,
            last_cv_error = ?,
            tailored_cv_filename = '',
            tailored_cv_path = '',
            tailored_export_id = NULL
        WHERE id = ?
        """,
        (plain, plain, job_id),
    )


def mark_job_cv_ready(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    filename: str,
    path: str,
    export_id: int | None,
) -> None:
    conn.execute(
        """
        UPDATE jobs
        SET cv_status = 'ready',
            cv_needed_reason = '',
            last_cv_error = '',
            tailored_cv_filename = ?,
            tailored_cv_path = ?,
            tailored_export_id = ?
        WHERE id = ?
        """,
        (filename, path, export_id, job_id),
    )


def tailored_cv_source_text(path: str | Path) -> str:
    """Read the saved CV text from the HTML draft beside the PDF, when present."""
    cv_path = Path(path)
    candidates = [cv_path.with_name("cv-draft.html"), cv_path]
    for candidate in candidates:
        if candidate.suffix.lower() in {".html", ".htm", ".txt"} and candidate.exists():
            return candidate.read_text(encoding="utf-8", errors="replace")
    html_path = cv_path.parent / "cv-draft.html"
    if html_path.exists():
        return html_path.read_text(encoding="utf-8", errors="replace")
    return ""


def tailored_cv_refresh_reasons(path: str | Path) -> list[str]:
    """Return current-checklist failures for a previously saved tailored CV."""
    text = tailored_cv_source_text(path)
    if not text.strip():
        return []
    low = text.lower()
    reasons: list[str] = []
    if "keyword familiarity" in low or re.search(r"\bkeywords?:", low):
        reasons.append("keywords label or keyword familiarity qualifier")
    if "it volunteering project at riverdale college (fictional)" not in low:
        reasons.append("education is missing IT volunteering project at Riverdale College (fictional)")
    if any(
        term in low
        for term in (
            "entra pim",
            "passwordless",
            "fido2",
            "sso configuration",
            "grc tooling",
            "privileged identity management",
        )
    ):
        reasons.append("keyword-only skill listed as an unqualified skill")
    if (
        "hands-on expertise in microsoft entra id administration, conditional access, privileged identity management"
        in low
    ):
        reasons.append("profile claims hands-on expertise beyond the master profile")
    if re.search(r"\bholds?\b[^.]{0,40}security check", low) or "clearance held" in low:
        reasons.append("SC wording")
    if "security check" in low and CLEARANCE_SENTENCE.lower() not in low:
        reasons.append("SC wording")
    return reasons


def job_tailored_cv(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT id, cv_status, cv_needed_reason, last_cv_error, tailored_cv_filename, tailored_cv_path, tailored_export_id
        FROM jobs WHERE id = ?
        """,
        (job_id,),
    ).fetchone()
    if row is None:
        return {"ok": False, "reason": "Job not found.", "filename": "", "path": ""}
    filename = recorded_cv_filename(str(row["tailored_cv_filename"] or ""))
    path = str(row["tailored_cv_path"] or "")
    status = str(row["cv_status"] or "")
    if status == "ready" and filename and path and Path(path).exists() and not is_generic_cv_filename(path):
        refresh = tailored_cv_refresh_reasons(path)
        if refresh:
            return {
                "ok": False,
                "reason": "CV needs refresh",
                "filename": filename,
                "path": path,
                "export_id": row["tailored_export_id"],
                "needs_refresh": True,
                "refresh_reasons": refresh,
            }
        return {
            "ok": True,
            "reason": "",
            "filename": filename,
            "path": path,
            "export_id": row["tailored_export_id"],
        }
    reason = str(row["cv_needed_reason"] or "") or "CV needed. Prepare a tailored CV for this role."
    return {"ok": False, "reason": reason, "filename": filename, "path": path}


def matched_job_id_for_application(
    conn: sqlite3.Connection, application: dict[str, Any] | sqlite3.Row
) -> int | None:
    keys = application.keys()
    if "job_id" in keys and application["job_id"]:
        row = conn.execute("SELECT id FROM jobs WHERE id = ?", (int(application["job_id"]),)).fetchone()
        if row is not None:
            return int(row["id"])
    url = ""
    if "canonical_url" in keys:
        url = str(application["canonical_url"] or "").strip()
    if url:
        job = conn.execute(
            "SELECT id FROM jobs WHERE canonical_url = ? OR url = ? OR resolved_url = ? ORDER BY id DESC LIMIT 1",
            (url, url, url),
        ).fetchone()
        if job is not None:
            return int(job["id"])
    employer = str(application["employer"] if "employer" in keys else "")
    role = str(application["role"] if "role" in keys else "")
    role_norm = str(application["role_norm"] if "role_norm" in keys else "") or normalise_title(role)
    if not employer.strip() or not role_norm:
        return None
    for row in conn.execute("SELECT id, company, title, title_norm FROM jobs ORDER BY id DESC").fetchall():
        job_title = str(row["title_norm"] or normalise_title(str(row["title"] or "")))
        if job_title == role_norm and employers_match(employer, str(row["company"] or "")):
            return int(row["id"])
    return None


def application_cv_record(
    conn: sqlite3.Connection, application: dict[str, Any] | sqlite3.Row
) -> dict[str, Any]:
    keys = application.keys()
    manual = recorded_cv_filename(str(application["cv_filename"] if "cv_filename" in keys else ""))
    if manual:
        return {"ok": True, "filename": manual, "reason": "", "source": "recorded"}
    job_id = matched_job_id_for_application(conn, application)
    if job_id is not None:
        tailored = job_tailored_cv(conn, job_id)
        if tailored["ok"]:
            return {
                "ok": True,
                "filename": tailored["filename"],
                "reason": "",
                "source": "tailored",
                "job_id": job_id,
            }
        return {
            "ok": False,
            "filename": "",
            "reason": tailored["reason"],
            "source": "",
            "job_id": job_id,
        }
    return {
        "ok": False,
        "filename": "",
        "reason": "No tailored CV recorded, and this application has no linked job page.",
        "source": "",
        "job_id": None,
    }


def job_ready_for_apply(conn: sqlite3.Connection, job_id: int) -> tuple[bool, str]:
    tailored = job_tailored_cv(conn, job_id)
    if tailored["ok"]:
        return True, ""
    return False, tailored["reason"]


def block_reason_for_applied_move(
    conn: sqlite3.Connection,
    *,
    kind: str,
    card_id: int,
) -> str:
    """Return a plain reason if this card cannot move to Applied, otherwise empty."""
    if kind == "application":
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            return "Application not found."
        record = application_cv_record(conn, row)
        if record["ok"]:
            return ""
        return record["reason"] or "CV needed before this can move to Applied."
    if kind == "job":
        ok, reason = job_ready_for_apply(conn, card_id)
        return "" if ok else (reason or "CV needed before this can move to Applied.")
    if kind == "tracker":
        row = conn.execute("SELECT * FROM tracker_items WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            return "Card not found."
        fake_app = {
            "employer": row["employer"],
            "role": row["role"],
            "role_norm": row["role_norm"],
            "canonical_url": row["canonical_url"] or row["url"],
            "cv_filename": "",
            "job_id": None,
        }
        record = application_cv_record(conn, fake_app)
        if record["ok"]:
            return ""
        return (
            record["reason"]
            or "CV needed. Link a job page, prepare a tailored CV, or record the CV filename first."
        )
    return "Unknown card kind."


def save_application_notes_and_cv(
    conn: sqlite3.Connection,
    application_id: int,
    *,
    notes: str | None = None,
    cv_filename: str | None = None,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Application not found."}
    new_notes = str(row["notes"] or "") if notes is None else notes
    new_cv = str(row["cv_filename"] or "") if cv_filename is None else cv_filename.strip()
    if new_cv and is_generic_cv_filename(new_cv):
        return {
            "ok": False,
            "message": "That is the generic base CV. Record the tailored CV filename used for this application.",
        }
    conn.execute(
        "UPDATE applications SET notes = ?, cv_filename = ?, updated_at = ? WHERE id = ?",
        (new_notes, new_cv, utc_now_iso(), application_id),
    )
    return {"ok": True, "message": "Application notes and CV filename saved.", "cv_filename": new_cv}


def create_or_link_job_for_application(
    conn: sqlite3.Connection,
    application_id: int,
    *,
    employer: str,
    role: str,
    url: str,
    description: str,
) -> dict[str, Any]:
    app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if app_row is None:
        return {"ok": False, "message": "Application not found."}
    employer_name = (employer or str(app_row["employer"] or "")).strip()
    role_name = (role or str(app_row["role"] or "")).strip()
    listing_url = (url or str(app_row["canonical_url"] or "")).strip()
    desc = (description or "").strip()
    if not employer_name or not role_name:
        return {"ok": False, "message": "Employer and role are needed to create a job page."}
    if not desc:
        return {"ok": False, "message": "Paste the job description so Prepare CV can tailor to this role."}

    existing_id = matched_job_id_for_application(conn, app_row)
    now = utc_now_iso()
    canon = canonicalise_url(listing_url) if listing_url else ""
    if existing_id is not None:
        conn.execute(
            """
            UPDATE jobs
            SET description = CASE WHEN length(?) >= length(description) THEN ? ELSE description END,
                url = CASE WHEN ? != '' THEN ? ELSE url END,
                canonical_url = CASE WHEN ? != '' THEN ? ELSE canonical_url END,
                last_seen = ?
            WHERE id = ?
            """,
            (desc, desc, listing_url, listing_url, canon, canon, now, existing_id),
        )
        job_id = existing_id
        message = "Linked the existing job page and saved the pasted description."
    else:
        source_job_id = f"application-{application_id}"
        conn.execute(
            """
            INSERT INTO jobs (
                source, source_job_id, url, canonical_url, resolved_url, title, title_norm,
                company, company_norm, location, location_norm, work_mode, description,
                first_seen, last_seen, user_status, dedupe_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unknown', ?, ?, ?, 'shortlisted', 'new')
            """,
            (
                "application",
                source_job_id,
                listing_url or f"application:{application_id}",
                canon,
                listing_url,
                role_name,
                normalise_title(role_name),
                employer_name,
                normalise_company(employer_name),
                str(app_row["location_work_pattern"] or ""),
                str(app_row["location_norm"] or ""),
                desc,
                now,
                now,
            ),
        )
        job_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        message = "Created a job page from this application. Prepare CV can now run."
    conn.execute(
        "UPDATE applications SET job_id = ?, canonical_url = CASE WHEN ? != '' THEN ? ELSE canonical_url END, updated_at = ? WHERE id = ?",
        (job_id, canon or listing_url, canon or listing_url, now, application_id),
    )
    return {"ok": True, "job_id": job_id, "message": message}


def attach_cv_filename_to_new_application(
    conn: sqlite3.Connection,
    application_id: int,
    job_id: int | None,
) -> str:
    filename = ""
    if job_id is not None:
        tailored = job_tailored_cv(conn, job_id)
        if tailored["ok"]:
            filename = str(tailored["filename"] or "")
            conn.execute(
                "UPDATE applications SET job_id = COALESCE(job_id, ?), cv_filename = CASE WHEN cv_filename = '' THEN ? ELSE cv_filename END, updated_at = ? WHERE id = ?",
                (job_id, filename, utc_now_iso(), application_id),
            )
            return filename
        conn.execute(
            "UPDATE applications SET job_id = COALESCE(job_id, ?) WHERE id = ?",
            (job_id, application_id),
        )
    return filename


def _parse_when(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    raw = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(raw[:10])
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _on_or_after_cutoff(*values: str) -> bool:
    for value in values:
        parsed = _parse_when(value)
        if parsed is not None and parsed >= CV_ACTION_CUTOFF:
            return True
        if (
            parsed is not None
            and len((value or "").strip()) == 10
            and parsed.date() > CV_ACTION_CUTOFF.date()
        ):
            return True
    return False


def _job_is_open_for_apply(conn: sqlite3.Connection, job_id: int) -> bool:
    job = conn.execute(
        "SELECT user_status, kanban_stage FROM jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    if job is None:
        return False
    stage = str(job["kanban_stage"] or "")
    if stage in APPLIED_KANBAN_STAGES or str(job["user_status"] or "") == "dismissed":
        return False
    applied = conn.execute(
        """
        SELECT 1 FROM applications
        WHERE job_id = ? AND COALESCE(date_applied, '') != ''
        LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if applied is not None and stage not in {"", "shortlist"}:
        return False
    if applied is not None and stage == "":
        return False
    queued = conn.execute(
        f"""
        SELECT 1 FROM apply_queue
        WHERE job_id = ? AND status IN ({", ".join("?" for _ in OPEN_QUEUE_STATUSES)})
        LIMIT 1
        """,
        (job_id, *OPEN_QUEUE_STATUSES),
    ).fetchone()
    return queued is not None or stage in {"", "shortlist"}


def _application_needs_action(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    stage = str(row["kanban_stage"] or "") if "kanban_stage" in row.keys() else ""  # noqa: SIM118
    if stage == "shortlist" or (not stage and not str(row["date_applied"] or "").strip()):
        return True
    if _on_or_after_cutoff(
        str(row["imported_at"] or ""), str(row["date_applied"] or ""), str(row["updated_at"] or "")
    ):
        return True
    job_id = matched_job_id_for_application(conn, row)
    if job_id is not None and _job_is_open_for_apply(conn, job_id):
        job = conn.execute("SELECT cv_status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is not None and str(job["cv_status"] or "") in {"needed", "ready"}:
            tailored = job_tailored_cv(conn, job_id)
            if tailored.get("needs_refresh") or str(job["cv_status"] or "") == "needed":
                return True
        queued = conn.execute(
            f"""
            SELECT 1 FROM apply_queue
            WHERE job_id = ? AND status IN ({", ".join("?" for _ in OPEN_QUEUE_STATUSES)})
            LIMIT 1
            """,
            (job_id, *OPEN_QUEUE_STATUSES),
        ).fetchone()
        if queued is not None:
            return True
    return False


def list_cv_issues(conn: sqlite3.Connection, *, historical: bool = False) -> dict[str, Any]:
    jobs_needed = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, title, company, cv_status, cv_needed_reason, tailored_cv_filename, tailored_cv_path
            FROM jobs
            WHERE cv_status = 'needed'
            ORDER BY id DESC
            """
        ).fetchall()
    ]
    for row in conn.execute(
        """
        SELECT id, title, company, cv_status, cv_needed_reason, tailored_cv_filename, tailored_cv_path
        FROM jobs
        WHERE cv_status = 'ready'
        ORDER BY id DESC
        """
    ).fetchall():
        tailored = job_tailored_cv(conn, int(row["id"]))
        if tailored.get("needs_refresh"):
            item = dict(row)
            item["cv_needed_reason"] = "CV needs refresh"
            jobs_needed.append(item)
    action_jobs: list[dict[str, Any]] = []
    historical_jobs: list[dict[str, Any]] = []
    for job in jobs_needed:
        if (
            _job_is_open_for_apply(conn, int(job["id"]))
            or str(job.get("cv_needed_reason") or "") == "CV needs refresh"
        ):
            action_jobs.append(job)
        else:
            historical_jobs.append(job)
    jobs_needed = action_jobs
    applications_missing: list[dict[str, Any]] = []
    historical_applications: list[dict[str, Any]] = []
    for row in conn.execute(
        """
        SELECT * FROM applications
        WHERE outcome_category NOT IN ('withdrawn', 'closed')
        ORDER BY id DESC
        """
    ).fetchall():
        if int(row["legacy_generic_cv"] or 0) == 1:
            continue
        record = application_cv_record(conn, row)
        if record["ok"]:
            continue
        item = dict(row)
        item["cv_issue_reason"] = record["reason"] or "no tailored CV recorded"
        item["linked_job_id"] = record.get("job_id")
        item["no_tailored_cv_recorded"] = True
        if _application_needs_action(conn, row):
            applications_missing.append(item)
        else:
            historical_applications.append(item)
    result = {
        "jobs_needed": jobs_needed,
        "applications_missing": applications_missing,
        "historical_jobs": historical_jobs if historical else [],
        "historical_applications": historical_applications if historical else [],
        "historical_total": len(historical_jobs) + len(historical_applications),
        "show_historical": historical,
        "total": len(jobs_needed) + len(applications_missing),
    }
    return result


def set_legacy_generic_cv(conn: sqlite3.Connection, application_id: int, enabled: bool) -> dict[str, Any]:
    """Mark or clear the legacy generic-CV note. This never unblocks Applied or the queue."""
    row = conn.execute("SELECT id FROM applications WHERE id = ?", (application_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "Application not found."}
    conn.execute(
        "UPDATE applications SET legacy_generic_cv = ?, updated_at = ? WHERE id = ?",
        (1 if enabled else 0, utc_now_iso(), application_id),
    )
    if enabled:
        return {"ok": True, "message": "Marked as a legacy generic CV sent before the tailored-CV rule."}
    return {"ok": True, "message": "Cleared the legacy generic CV mark."}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generic_cv_hashes(settings: Settings | None = None) -> set[str]:
    s = settings or get_settings()
    hashes: set[str] = set()
    candidates = [
        s.exports_dir / "Alex-Morgan-IAM-CV.pdf",
        BASE_DIR / "data" / "exports" / "Alex-Morgan-IAM-CV.pdf",
        BASE_DIR / "data" / "Alex-Morgan-IAM-CV.pdf",
        BASE_DIR / "Alex-Morgan-IAM-CV.pdf",
    ]
    if s.exports_dir.exists():
        candidates.extend(s.exports_dir.rglob("Alex-Morgan-IAM-CV.pdf"))
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve() if path.exists() else path
        if resolved in seen or not path.exists() or not path.is_file():
            continue
        seen.add(resolved)
        hashes.add(_sha256_file(path))
    return hashes


def safe_cv_filename(original: str) -> str:
    name = Path(original or "cv").name
    suffix = Path(name).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).stem).strip(".-") or "cv"
    return f"{stem}{suffix}"


def _looks_like_pdf(data: bytes) -> bool:
    return data.startswith(b"%PDF")


def _looks_like_docx(data: bytes) -> bool:
    return data.startswith(b"PK")


def save_manual_cv_upload(
    conn: sqlite3.Connection,
    *,
    filename: str,
    data: bytes,
    application_id: int | None = None,
    job_id: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Save a manually uploaded CV and treat it as the tailored file for the hard block."""
    s = settings or get_settings()
    if application_id is None and job_id is None:
        return {"ok": False, "message": "Choose an application or job page for this CV."}
    if not data:
        return {"ok": False, "message": "The uploaded file was empty."}
    if len(data) > MAX_CV_UPLOAD_BYTES:
        return {"ok": False, "message": "That file is too large. Use a PDF or DOCX under 5 MB."}
    safe_name = safe_cv_filename(filename)
    suffix = Path(safe_name).suffix.lower()
    if suffix not in ALLOWED_CV_SUFFIXES:
        return {"ok": False, "message": "Upload a PDF or DOCX file."}
    if is_generic_cv_filename(safe_name) or is_generic_cv_filename(filename):
        return {"ok": False, "message": "That is the generic base CV. Upload the tailored CV for this role."}
    if suffix == ".pdf" and not _looks_like_pdf(data):
        return {"ok": False, "message": "That file is not a PDF."}
    if suffix == ".docx" and not _looks_like_docx(data):
        return {"ok": False, "message": "That file is not a DOCX."}
    if _sha256_bytes(data) in generic_cv_hashes(s):
        return {
            "ok": False,
            "message": "That file is a copy of the generic base CV. Upload the tailored CV for this role.",
        }

    folder_id = f"app-{application_id}" if application_id is not None else f"job-{job_id}"
    dest_dir = s.exports_dir / "manual" / folder_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / safe_name
    dest.write_bytes(data)

    page_count = count_pdf_pages(dest) if suffix == ".pdf" else 0
    warning = ""
    if suffix == ".pdf" and page_count != 2:
        warning = f" This PDF has {page_count} page(s). A CV should be exactly 2 pages."

    if job_id is not None:
        mark_job_cv_ready(conn, job_id, filename=safe_name, path=str(dest), export_id=None)
    if application_id is not None:
        conn.execute(
            """
            UPDATE applications
            SET cv_filename = ?, cv_path = ?, cv_page_count = ?, updated_at = ?
            WHERE id = ?
            """,
            (safe_name, str(dest), page_count or None, utc_now_iso(), application_id),
        )
        linked = job_id
        if linked is None:
            app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
            if app_row is not None:
                linked = matched_job_id_for_application(conn, app_row)
        if linked is not None:
            mark_job_cv_ready(conn, linked, filename=safe_name, path=str(dest), export_id=None)

    message = f"Saved {safe_name}."
    if page_count:
        message += f" PDF page count: {page_count}."
    message += warning
    return {
        "ok": True,
        "message": message.strip(),
        "filename": safe_name,
        "path": str(dest),
        "page_count": page_count,
        "warning": warning.strip(),
    }


def safe_stored_cv_path(path: str, exports_dir: Path) -> Path | None:
    """Return a CV path only when it stays inside the exports folder."""
    text = (path or "").strip()
    if not text or ".." in Path(text).parts:
        return None
    resolved = Path(text).resolve()
    root = exports_dir.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    if not resolved.is_file() or resolved.suffix.lower() not in ALLOWED_CV_SUFFIXES:
        return None
    return resolved


def stored_cv_for_job(conn: sqlite3.Connection, job_id: int, exports_dir: Path) -> dict[str, Any]:
    row = conn.execute(
        "SELECT tailored_cv_filename, tailored_cv_path, tailored_export_id FROM jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        return {"ok": False}
    path = safe_stored_cv_path(str(row["tailored_cv_path"] or ""), exports_dir)
    if path is None:
        return {"ok": False}
    meta = latest_pack_meta(conn, job_id)
    page_count = meta.get("page_count")
    if not page_count and path.suffix.lower() == ".pdf":
        page_count = count_pdf_pages(path)
    uploaded_at = ""
    export_id = row["tailored_export_id"]
    if export_id:
        export = conn.execute("SELECT created_at FROM exports_log WHERE id = ?", (int(export_id),)).fetchone()
        if export is not None:
            uploaded_at = str(export["created_at"] or "")
    if not uploaded_at:
        uploaded_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
    return {
        "ok": True,
        "filename": recorded_cv_filename(str(row["tailored_cv_filename"] or path.name)) or path.name,
        "path": str(path),
        "page_count": int(page_count or 0),
        "uploaded_at": uploaded_at,
        "content_type": CV_CONTENT_TYPES[path.suffix.lower()],
    }


def stored_cv_for_application(
    conn: sqlite3.Connection, application_id: int, exports_dir: Path
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if row is None:
        return {"ok": False}
    path = safe_stored_cv_path(str(row["cv_path"] or ""), exports_dir)
    if path is None:
        job_id = matched_job_id_for_application(conn, row)
        if job_id is not None:
            return stored_cv_for_job(conn, job_id, exports_dir)
        return {"ok": False}
    page_count = row["cv_page_count"]
    if not page_count and path.suffix.lower() == ".pdf":
        page_count = count_pdf_pages(path)
    uploaded_at = (
        str(row["updated_at"] or "") or datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
    )
    return {
        "ok": True,
        "filename": recorded_cv_filename(str(row["cv_filename"] or path.name)) or path.name,
        "path": str(path),
        "page_count": int(page_count or 0),
        "uploaded_at": uploaded_at,
        "content_type": CV_CONTENT_TYPES[path.suffix.lower()],
    }


def latest_pack_meta(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT meta_json FROM exports_log
        WHERE export_type = 'tailored_pack' AND job_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if row is None:
        return {}
    try:
        data = json.loads(row["meta_json"] or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}
