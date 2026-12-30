"""Fetch a full job advert when the stored description is only a short hunt note."""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx

from app.config import USER_AGENT
from app.engine.normalize import html_to_plain_text

MIN_FULL_ADVERT_CHARS = 1500
_AUTHWALL_MARKERS = (
    "sign in",
    "join linkedin",
    "authwall",
    "agree & join",
    "new to linkedin",
    "join now",
)


def is_login_or_authwall(text: str, url: str = "") -> bool:
    """LinkedIn login and authwall pages are not job adverts."""
    low = (text or "").lower()
    if not low.strip():
        return False
    hits = sum(1 for marker in _AUTHWALL_MARKERS if marker in low)
    linkedin = "linkedin.com" in (url or "").lower() or "linkedin" in low
    if "authwall" in low:
        return True
    if linkedin and hits >= 2:
        return True
    return bool(linkedin and "sign in" in low and ("join linkedin" in low or "join now" in low))


def job_advert_url(job: dict[str, Any]) -> str:
    for key in ("resolved_url", "url", "canonical_url"):
        value = str(job.get(key) or "").strip()
        if value.startswith(("http://", "https://")):
            return value
    return ""


def fetch_advert_text(url: str, client: httpx.Client | None = None, timeout: float = 12.0) -> str:
    """GET the advert page and extract plain text. Never submits an application."""
    if not url.startswith(("http://", "https://")):
        return ""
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
        resp = http.get(url)
        if resp.status_code >= 400:
            return ""
        raw = resp.text or ""
        text = html_to_plain_text(raw) if "<" in raw else raw
        plain = " ".join(text.split())
        if is_login_or_authwall(plain, url) or is_login_or_authwall(raw, url):
            return ""
        return plain
    except httpx.HTTPError:
        return ""
    finally:
        if own_client:
            http.close()


def ensure_full_job_description(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any], str]:
    """Save a fetched advert when the stored note is short. Return a CV-needed reason if still incomplete."""
    description = str(job.get("description") or "").strip()
    url = job_advert_url(job)
    if is_login_or_authwall(description, url):
        description = ""
        job = dict(job)
        job["description"] = ""
        conn.execute("UPDATE jobs SET description = '' WHERE id = ?", (int(job["id"]),))
    if len(description) >= MIN_FULL_ADVERT_CHARS:
        return job, ""
    if job.get("source") == "demo":
        return job, "" if description else "full job advert needed"
    if url:
        fetched = fetch_advert_text(url, client=client)
        if fetched and not is_login_or_authwall(fetched, url) and len(fetched) > len(description):
            conn.execute("UPDATE jobs SET description = ? WHERE id = ?", (fetched, int(job["id"])))
            job = dict(job)
            job["description"] = fetched
            description = fetched
    if len(description) < MIN_FULL_ADVERT_CHARS:
        return job, "full job advert needed"
    return job, ""
