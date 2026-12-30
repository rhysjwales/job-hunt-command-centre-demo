"""Greenhouse public job board API collector (HTTP GET only)."""

from __future__ import annotations

from typing import Any

import httpx

from app.collectors.base import CollectedJob
from app.config import USER_AGENT
from app.engine.normalize import (
    detect_work_mode,
    html_to_plain_text,
    infer_salary_period,
    parse_flexible_date,
    parse_salary_text,
)


def parse_greenhouse_payload(payload: dict[str, Any], token: str, label: str = "") -> list[CollectedJob]:
    """Parse JSON from Greenhouse boards-api into CollectedJob objects."""
    jobs_out: list[CollectedJob] = []
    for item in payload.get("jobs", []):
        job_id = str(item.get("id") or "")
        title = str(item.get("title") or "").strip()
        if not job_id or not title:
            continue

        url = str(item.get("absolute_url") or f"https://boards.greenhouse.io/{token}/jobs/{job_id}")
        company = str(item.get("company_name") or label or token).strip()
        loc_obj = item.get("location") or {}
        location = str(loc_obj.get("name") or "").strip()
        desc = html_to_plain_text(str(item.get("content") or ""))
        posted = parse_flexible_date(str(item.get("first_published") or item.get("updated_at") or "")).iso

        sal_min: float | None = None
        sal_max: float | None = None
        sal_period = "unknown"
        sal_currency = "GBP"
        sal_raw = ""

        pay_ranges = item.get("pay_input_ranges") or []
        if isinstance(pay_ranges, list) and pay_ranges:
            pr = pay_ranges[0]
            if isinstance(pr, dict):
                min_c = pr.get("min_cents")
                max_c = pr.get("max_cents")
                if isinstance(min_c, (int, float)) and min_c > 0:
                    sal_min = round(min_c / 100.0, 2)
                if isinstance(max_c, (int, float)) and max_c > 0:
                    sal_max = round(max_c / 100.0, 2)
                sal_currency = str(pr.get("currency_type") or "GBP")
                sal_period = infer_salary_period(sal_min, sal_max)
                if sal_min or sal_max:
                    sal_raw = f"{sal_currency} {sal_min or ''}-{sal_max or ''}"

        if sal_min is None and sal_max is None and desc:
            parsed_sal = parse_salary_text(desc)
            if parsed_sal.min_amount or parsed_sal.max_amount:
                sal_min = parsed_sal.min_amount
                sal_max = parsed_sal.max_amount
                sal_period = parsed_sal.period
                sal_currency = parsed_sal.currency

        work_mode = detect_work_mode(location, desc)
        jobs_out.append(
            CollectedJob(
                source=f"greenhouse:{token}",
                source_job_id=job_id,
                url=url,
                title=title,
                company=company,
                location=location,
                work_mode=work_mode,
                salary_min=sal_min,
                salary_max=sal_max,
                salary_period=sal_period,
                salary_currency=sal_currency,
                salary_raw=sal_raw,
                description=desc,
                posted_date=posted,
            )
        )
    return jobs_out


def fetch_greenhouse_board(
    token: str,
    label: str = "",
    client: httpx.Client | None = None,
    timeout: float = 20.0,
) -> list[CollectedJob]:
    """Fetch public postings from a Greenhouse board via HTTP GET."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true&pay_transparency=true"
    own = client is None
    http = client or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
    try:
        resp = http.get(url)
        resp.raise_for_status()
        return parse_greenhouse_payload(resp.json(), token=token, label=label)
    finally:
        if own:
            http.close()
