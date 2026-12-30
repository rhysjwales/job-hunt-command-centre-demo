"""Optional Reed UK API collector (HTTP GET with Basic Auth; skipped gracefully if key is absent)."""

from __future__ import annotations

from typing import Any

import httpx

from app.collectors.base import CollectedJob
from app.config import USER_AGENT, Settings, get_settings
from app.engine.normalize import (
    detect_work_mode,
    html_to_plain_text,
    infer_salary_period,
    parse_flexible_date,
)
from app.engine.resolver import resolve_url


def parse_reed_item(item: dict[str, Any], detail: dict[str, Any] | None = None) -> CollectedJob | None:
    """Build a CollectedJob from Reed search item plus optional job detail payload."""
    job_id = str(item.get("jobId") or (detail or {}).get("jobId") or "")
    title = str(item.get("jobTitle") or (detail or {}).get("jobTitle") or "").strip()
    if not job_id or not title:
        return None

    company = str(item.get("employerName") or (detail or {}).get("employerName") or "Unknown").strip()
    location = str(item.get("locationName") or (detail or {}).get("locationName") or "UK").strip()
    url = str(
        (detail or {}).get("externalUrl")
        or (detail or {}).get("jobUrl")
        or item.get("jobUrl")
        or f"https://www.reed.co.uk/jobs/{job_id}"
    )
    raw_desc = str((detail or {}).get("jobDescription") or item.get("jobDescription") or "")
    desc = html_to_plain_text(raw_desc) if "<" in raw_desc else raw_desc.strip()

    sal_min: float | None = None
    sal_max: float | None = None
    explicit_period = "unknown"
    src = detail or item
    if isinstance(src.get("yearlyMinimumSalary"), (int, float)):
        sal_min = float(src["yearlyMinimumSalary"])
        explicit_period = "annual"
    elif isinstance(src.get("minimumSalary"), (int, float)):
        sal_min = float(src["minimumSalary"])
    if isinstance(src.get("yearlyMaximumSalary"), (int, float)):
        sal_max = float(src["yearlyMaximumSalary"])
        explicit_period = "annual"
    elif isinstance(src.get("maximumSalary"), (int, float)):
        sal_max = float(src["maximumSalary"])

    sal_type = str(src.get("salaryType") or "").lower()
    if "day" in sal_type:
        explicit_period = "day"
    elif "hour" in sal_type:
        explicit_period = "hour"
    elif "annum" in sal_type or "year" in sal_type:
        explicit_period = "annual"

    sal_period = infer_salary_period(sal_min, sal_max, explicit_period)
    sal_raw = str(src.get("salary") or "")
    if not sal_raw and (sal_min or sal_max):
        sal_raw = f"£{sal_min or ''}-{sal_max or ''} ({sal_period})"

    posted = parse_flexible_date(str(src.get("datePosted") or item.get("date") or "")).iso
    return CollectedJob(
        source="reed",
        source_job_id=job_id,
        url=url,
        title=title,
        company=company,
        location=location,
        country_code="GB",
        work_mode=detect_work_mode(location, desc),
        salary_min=sal_min,
        salary_max=sal_max,
        salary_period=sal_period,
        salary_currency="GBP",
        salary_raw=sal_raw,
        description=desc,
        posted_date=posted,
    )


def fetch_reed_jobs(
    query: str,
    location: str = "",
    results_to_skip: int = 0,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    timeout: float = 20.0,
    max_details: int = 15,
    resolve_redirects: bool = True,
    resolve_client: httpx.Client | None = None,
) -> list[CollectedJob]:
    """Fetch Reed UK job listings via HTTP GET using Basic Auth (API key as username, blank password)."""
    s = settings or get_settings()
    if not s.reed_api_key:
        return []

    params: dict[str, Any] = {
        "keywords": query,
        "resultsToTake": 25,
        "resultsToSkip": results_to_skip,
    }
    if location and location.lower() not in ("uk", "remote"):
        params["locationName"] = location

    own = client is None
    http = client or httpx.Client(
        timeout=timeout,
        auth=(s.reed_api_key, ""),
        headers={"User-Agent": USER_AGENT},
    )
    # Never send Reed Basic Auth credentials to external redirect targets
    own_res = resolve_client is None
    res_http = resolve_client or httpx.Client(
        timeout=10.0,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    try:
        resp = http.get("https://www.reed.co.uk/api/1.0/search", params=params)
        resp.raise_for_status()
        results = resp.json().get("results") or []
        jobs_out: list[CollectedJob] = []
        for idx, item in enumerate(results):
            detail: dict[str, Any] | None = None
            jid = item.get("jobId")
            if jid and idx < max_details:
                try:
                    d_resp = http.get(f"https://www.reed.co.uk/api/1.0/jobs/{jid}")
                    if d_resp.status_code == 200:
                        detail = d_resp.json()
                except httpx.HTTPError:
                    pass
            job = parse_reed_item(item, detail=detail)
            if job is not None:
                if resolve_redirects and detail and detail.get("externalUrl"):
                    job.resolved_url = resolve_url(str(detail["externalUrl"]), client=res_http)
                jobs_out.append(job)
        return jobs_out
    finally:
        if own:
            http.close()
        if own_res:
            res_http.close()
