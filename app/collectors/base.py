"""Shared collector data model, filtering, and database upsert helpers."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from app.db import utc_now_iso
from app.engine.normalize import (
    detect_work_mode,
    is_uk_location,
    normalise_company,
    normalise_location,
    normalise_title,
)
from app.engine.resolver import canonicalise_url


@dataclass
class CollectedJob:
    source: str
    source_job_id: str
    url: str
    title: str
    company: str
    location: str = ""
    country_code: str = ""
    work_mode: str = "unknown"
    salary_min: float | None = None
    salary_max: float | None = None
    salary_period: str = "unknown"
    salary_currency: str = "GBP"
    salary_estimated: bool = False
    salary_raw: str = ""
    description: str = ""
    posted_date: str | None = None
    resolved_url: str = ""


def passes_title_prefilter(title: str, prefilter_cfg: dict[str, Any]) -> bool:
    """Check whether a job title matches the broad configurable include/exclude prefilter."""
    if not prefilter_cfg or not prefilter_cfg.get("enabled", True):
        return True
    low = f" {(title or '').lower()} "
    excludes = [str(k).lower() for k in prefilter_cfg.get("exclude_keywords", [])]
    for ex in excludes:
        if ex and ex in low:
            return False

    includes = [str(k).lower() for k in prefilter_cfg.get("include_keywords", [])]
    if not includes:
        return True
    return any(inc in low for inc in includes if inc)


def upsert_collected_job(conn: sqlite3.Connection, job: CollectedJob) -> str:
    """Insert or update a collected job. Returns 'new' or 'updated'."""
    now = utc_now_iso()
    resolved = canonicalise_url(job.resolved_url) if job.resolved_url else ""
    canon_url = resolved or canonicalise_url(job.url)
    title_norm = normalise_title(job.title)
    company_norm = normalise_company(job.company)
    location_norm = normalise_location(job.location)
    work_mode = (
        job.work_mode
        if job.work_mode not in ("", "unknown")
        else detect_work_mode(job.location, job.description)
    )

    existing = conn.execute(
        "SELECT id, resolved_url FROM jobs WHERE source = ? AND source_job_id = ?",
        (job.source, job.source_job_id),
    ).fetchone()

    if existing is not None:
        final_resolved = resolved or str(existing["resolved_url"] or "")
        final_canon = canonicalise_url(final_resolved) if final_resolved else canon_url
        conn.execute(
            """
            UPDATE jobs
            SET url = ?,
                canonical_url = ?,
                resolved_url = ?,
                title = ?,
                title_norm = ?,
                company = ?,
                company_norm = ?,
                location = ?,
                location_norm = ?,
                work_mode = ?,
                salary_min = ?,
                salary_max = ?,
                salary_period = ?,
                salary_currency = ?,
                salary_estimated = ?,
                salary_raw = ?,
                description = CASE WHEN length(?) >= length(description) THEN ? ELSE description END,
                posted_date = COALESCE(?, posted_date),
                last_seen = ?
            WHERE id = ?
            """,
            (
                job.url,
                final_canon,
                final_resolved,
                job.title,
                title_norm,
                job.company,
                company_norm,
                job.location,
                location_norm,
                work_mode,
                job.salary_min,
                job.salary_max,
                job.salary_period,
                job.salary_currency,
                int(job.salary_estimated),
                job.salary_raw,
                job.description,
                job.description,
                job.posted_date,
                now,
                existing["id"],
            ),
        )
        return "updated"

    conn.execute(
        """
        INSERT INTO jobs (
            source, source_job_id, url, canonical_url, resolved_url, title, title_norm,
            company, company_norm, location, location_norm, work_mode,
            salary_min, salary_max, salary_period, salary_currency,
            salary_estimated, salary_raw, description, posted_date,
            first_seen, last_seen
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job.source,
            job.source_job_id,
            job.url,
            canon_url,
            resolved,
            job.title,
            title_norm,
            job.company,
            company_norm,
            job.location,
            location_norm,
            work_mode,
            job.salary_min,
            job.salary_max,
            job.salary_period,
            job.salary_currency,
            int(job.salary_estimated),
            job.salary_raw,
            job.description,
            job.posted_date,
            now,
            now,
        ),
    )
    return "new"


def filter_and_store_jobs(
    conn: sqlite3.Connection,
    collector: str,
    board_label: str,
    jobs: list[CollectedJob],
    uk_only: bool,
    prefilter_cfg: dict[str, Any],
    started_at: str,
) -> dict[str, int]:
    """Filter collected jobs by UK location and title prefilter, store kept jobs, and log collector_runs."""
    fetched = len(jobs)
    kept = 0
    dropped_non_uk = 0
    dropped_title = 0
    new_count = 0
    updated_count = 0

    for job in jobs:
        if uk_only and not is_uk_location(job.location, job.country_code, job.description):
            dropped_non_uk += 1
            continue
        if not passes_title_prefilter(job.title, prefilter_cfg):
            dropped_title += 1
            continue
        kept += 1
        outcome = upsert_collected_job(conn, job)
        if outcome == "new":
            new_count += 1
        else:
            updated_count += 1

    conn.execute(
        """
        INSERT INTO collector_runs (
            collector, board_label, started_at, finished_at, status,
            fetched_count, kept_count, dropped_non_uk, dropped_title_filter,
            new_count, updated_count, message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            collector,
            board_label,
            started_at,
            utc_now_iso(),
            "ok",
            fetched,
            kept,
            dropped_non_uk,
            dropped_title,
            new_count,
            updated_count,
            f"Fetched {fetched}, kept {kept} (dropped {dropped_non_uk} non-UK, {dropped_title} title filter).",
        ),
    )
    return {
        "fetched": fetched,
        "kept": kept,
        "dropped_non_uk": dropped_non_uk,
        "dropped_title_filter": dropped_title,
        "new": new_count,
        "updated": updated_count,
    }


def log_collector_event(
    conn: sqlite3.Connection,
    collector: str,
    board_label: str,
    started_at: str,
    status: str,
    message: str,
) -> None:
    conn.execute(
        """
        INSERT INTO collector_runs (
            collector, board_label, started_at, finished_at, status, message
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (collector, board_label, started_at, utc_now_iso(), status, message),
    )
