"""HTTP liveness checking for collected job postings (strictly GET, polite rate limiting)."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from app.config import USER_AGENT
from app.db import utc_now_iso
from app.engine.resolver import canonicalise_url

CLOSED_PHRASES = (
    "no longer accepting applications",
    "job has expired",
    "this job is no longer available",
    "position filled",
    "vacancy closed",
    "this vacancy has closed",
    "job not found",
    "this position is closed",
    "applications are closed",
    "this job posting is no longer active",
    "the job you are looking for is no longer available",
    "sorry, this job is closed",
    "this role has been filled",
    "this job has been closed",
    "job posting has expired",
)

GENERIC_SEARCH_PATHS = {
    "",
    "/",
    "/jobs",
    "/careers",
    "/search",
    "/vacancies",
    "/job-search",
    "/jobs/search",
    "/careers/jobs",
    "/opportunities",
}


@dataclass(frozen=True)
class LivenessResult:
    status: str  # live | closed | unknown | error
    reason: str
    final_url: str
    http_status: int | None


def _looks_like_generic_search_redirect(original_url: str, final_url: str) -> bool:
    orig = urlparse(canonicalise_url(original_url))
    fin = urlparse(canonicalise_url(final_url))
    orig_path = (orig.path or "/").rstrip("/").lower()
    fin_path = (fin.path or "/").rstrip("/").lower()
    if orig_path == fin_path:
        return False
    # Original looked like a specific job detail path, final landed on a generic board/search page
    if len(orig_path.split("/")) >= 3 and fin_path in GENERIC_SEARCH_PATHS:
        return True
    return any(seg in fin_path for seg in ("/search", "/job-search", "/expired", "/closed")) and not any(
        seg in orig_path for seg in ("/search", "/job-search")
    )


def check_url_liveness(
    url: str,
    client: httpx.Client | None = None,
    timeout: float = 12.0,
) -> LivenessResult:
    """Check whether a job URL is live, closed, unknown, or errored using HTTP GET only."""
    if not url or not url.startswith(("http://", "https://")):
        return LivenessResult("unknown", "Missing or non-HTTP URL", url, None)

    own_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        max_redirects=6,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    try:
        try:
            resp = http.get(url)
        except httpx.TimeoutException:
            return LivenessResult("error", "Request timed out", url, None)
        except httpx.HTTPError as exc:
            return LivenessResult("error", f"HTTP error: {type(exc).__name__}", url, None)

        final_url = canonicalise_url(str(resp.url))
        code = resp.status_code

        if code in (404, 410):
            return LivenessResult("closed", f"HTTP {code} (not found or gone)", final_url, code)
        if code in (403, 429):
            return LivenessResult(
                "unknown", f"HTTP {code} (access restricted or rate limited)", final_url, code
            )
        if code >= 500:
            return LivenessResult("error", f"HTTP {code} (server error)", final_url, code)
        if code >= 400:
            return LivenessResult("unknown", f"HTTP {code}", final_url, code)

        if _looks_like_generic_search_redirect(url, final_url):
            return LivenessResult("closed", "Redirected to generic search or careers page", final_url, code)

        # Scan text for closed-job phrases (bounded slice to stay fast)
        body_low = re.sub(r"\s+", " ", (resp.text or "")[:120000].lower())
        for phrase in CLOSED_PHRASES:
            if phrase in body_low:
                return LivenessResult("closed", f"Matched closed phrase: '{phrase}'", final_url, code)

        return LivenessResult("live", f"HTTP {code} OK", final_url, code)
    finally:
        if own_client:
            http.close()


def check_jobs_liveness(
    conn: sqlite3.Connection,
    limit: int = 150,
    delay_seconds: float = 0.2,
    client: httpx.Client | None = None,
    only_unchecked: bool = False,
) -> dict[str, int]:
    """Run polite liveness checks across jobs in the database and update their status."""
    where_clause = "WHERE liveness_checked_at IS NULL" if only_unchecked else ""
    rows = conn.execute(
        f"""
        SELECT id, url, resolved_url
        FROM jobs
        {where_clause}
        ORDER BY
            CASE WHEN liveness_checked_at IS NULL THEN 0 ELSE 1 END,
            fit_score DESC,
            liveness_checked_at ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    counts = {"checked": 0, "live": 0, "closed": 0, "unknown": 0, "error": 0}
    conn.commit()
    own_client = client is None
    http = client or httpx.Client(
        timeout=12.0,
        follow_redirects=True,
        max_redirects=6,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-GB,en;q=0.9"},
    )
    try:
        for idx, row in enumerate(rows):
            if idx > 0 and delay_seconds > 0:
                time.sleep(delay_seconds)
            target = row["resolved_url"] or row["url"]
            res = check_url_liveness(target, client=http)
            now = utc_now_iso()
            # Persist resolved final URL when live (avoid overwriting with error or generic closed search page)
            new_resolved = res.final_url if (res.status == "live" and res.final_url) else ""
            conn.execute(
                """
                UPDATE jobs
                SET liveness_status = ?,
                    liveness_reason = ?,
                    liveness_checked_at = ?,
                    resolved_url = CASE WHEN ? != '' THEN ? ELSE resolved_url END,
                    canonical_url = CASE WHEN ? != '' THEN ? ELSE canonical_url END
                WHERE id = ?
                """,
                (
                    res.status,
                    res.reason,
                    now,
                    new_resolved,
                    new_resolved,
                    new_resolved,
                    new_resolved,
                    row["id"],
                ),
            )
            counts["checked"] += 1
            counts[res.status] = counts.get(res.status, 0) + 1
            conn.commit()
    finally:
        if own_client:
            http.close()
    return counts
