"""Optional Adzuna UK API collector (HTTP GET only; skipped gracefully if keys are absent)."""

from __future__ import annotations

from typing import Any

import httpx

from app.collectors.base import CollectedJob
from app.config import USER_AGENT, Settings, get_settings
from app.engine.normalize import detect_work_mode, infer_salary_period, parse_flexible_date
from app.engine.resolver import resolve_url


def parse_adzuna_payload(payload: dict[str, Any]) -> list[CollectedJob]:
    """Parse Adzuna UK search JSON, flagging predicted salaries and inferring day rates (<2000)."""
    jobs_out: list[CollectedJob] = []
    for item in payload.get("results", []):
        job_id = str(item.get("id") or "")
        title = str(item.get("title") or "").strip()
        if not job_id or not title:
            continue

        company = str((item.get("company") or {}).get("display_name") or "Unknown").strip()
        location = str((item.get("location") or {}).get("display_name") or "UK").strip()
        url = str(item.get("redirect_url") or "")
        desc = str(item.get("description") or "").strip()
        posted = parse_flexible_date(str(item.get("created") or "")).iso

        sal_min = float(item["salary_min"]) if isinstance(item.get("salary_min"), (int, float)) else None
        sal_max = float(item["salary_max"]) if isinstance(item.get("salary_max"), (int, float)) else None
        predicted = str(item.get("salary_is_predicted") or "0") == "1"
        sal_period = infer_salary_period(sal_min, sal_max)
        sal_raw = ""
        if sal_min or sal_max:
            sal_raw = f"£{sal_min or ''}-{sal_max or ''} ({sal_period})"
            if predicted:
                sal_raw += " [estimated]"

        jobs_out.append(
            CollectedJob(
                source="adzuna",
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
                salary_estimated=predicted,
                salary_raw=sal_raw,
                description=desc,
                posted_date=posted,
            )
        )
    return jobs_out


def fetch_adzuna_jobs(
    query: str,
    location: str = "",
    page: int = 1,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    timeout: float = 20.0,
    resolve_redirects: bool = True,
) -> list[CollectedJob]:
    """Fetch Adzuna UK job listings via HTTP GET. Resolves redirect_url to direct employer/ATS links."""
    s = settings or get_settings()
    if not s.adzuna_app_id or not s.adzuna_app_key:
        return []

    params: dict[str, Any] = {
        "app_id": s.adzuna_app_id,
        "app_key": s.adzuna_app_key,
        "what": query,
        "salary_include_unknown": 1,
        "results_per_page": 25,
    }
    if location and location.lower() not in ("uk", "remote"):
        params["where"] = location

    url = f"https://api.adzuna.com/v1/api/jobs/gb/search/{page}"
    own = client is None
    http = client or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
    resolve_http = client or httpx.Client(
        timeout=10.0, follow_redirects=False, headers={"User-Agent": USER_AGENT}
    )
    try:
        resp = http.get(url, params=params)
        resp.raise_for_status()
        jobs = parse_adzuna_payload(resp.json())
        if resolve_redirects:
            for job in jobs:
                if job.url:
                    job.resolved_url = resolve_url(job.url, client=resolve_http)
        return jobs
    finally:
        if own:
            http.close()
            resolve_http.close()
