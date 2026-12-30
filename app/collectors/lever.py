"""Lever public job postings API collector (HTTP GET only)."""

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


def parse_lever_payload(payload: list[dict[str, Any]], site: str, label: str = "") -> list[CollectedJob]:
    """Parse JSON list from Lever postings API into CollectedJob objects."""
    jobs_out: list[CollectedJob] = []
    for item in payload:
        job_id = str(item.get("id") or "")
        title = str(item.get("text") or "").strip()
        if not job_id or not title:
            continue

        cats = item.get("categories") or {}
        location = str(cats.get("location") or "").strip()
        country = str(item.get("country") or "").strip()
        url = str(item.get("hostedUrl") or item.get("applyUrl") or f"https://jobs.lever.co/{site}/{job_id}")
        company = (label or site).strip()

        parts: list[str] = []
        if item.get("descriptionPlain"):
            parts.append(str(item["descriptionPlain"]))
        for lst in item.get("lists") or []:
            if isinstance(lst, dict):
                heading = str(lst.get("text") or "").strip()
                content = html_to_plain_text(str(lst.get("content") or ""))
                if heading:
                    parts.append(heading)
                if content:
                    parts.append(content)
        if item.get("additionalPlain"):
            parts.append(str(item["additionalPlain"]))
        desc = "\n\n".join(p.strip() for p in parts if p and p.strip())

        wp = str(item.get("workplaceType") or "").strip().lower()
        work_mode = wp if wp in ("remote", "hybrid", "onsite") else detect_work_mode(location, desc)
        if wp == "on-site":
            work_mode = "onsite"

        sal_min: float | None = None
        sal_max: float | None = None
        sal_period = "unknown"
        sal_currency = "GBP"
        sal_raw = ""
        sr = item.get("salaryRange")
        if isinstance(sr, dict):
            if isinstance(sr.get("min"), (int, float)):
                sal_min = float(sr["min"])
            if isinstance(sr.get("max"), (int, float)):
                sal_max = float(sr["max"])
            sal_currency = str(sr.get("currency") or "GBP")
            interval = str(sr.get("interval") or "").lower()
            explicit = (
                "annual"
                if "year" in interval
                else ("day" if "day" in interval else ("hour" if "hour" in interval else "unknown"))
            )
            sal_period = infer_salary_period(sal_min, sal_max, explicit)
            if sal_min or sal_max:
                sal_raw = f"{sal_currency} {sal_min or ''}-{sal_max or ''} {interval}".strip()
        if sal_min is None and sal_max is None and desc:
            parsed_sal = parse_salary_text(desc)
            if parsed_sal.min_amount or parsed_sal.max_amount:
                sal_min = parsed_sal.min_amount
                sal_max = parsed_sal.max_amount
                sal_period = parsed_sal.period
                sal_currency = parsed_sal.currency

        posted = parse_flexible_date(str(item.get("createdAt") or "")).iso
        jobs_out.append(
            CollectedJob(
                source=f"lever:{site}",
                source_job_id=job_id,
                url=url,
                title=title,
                company=company,
                location=location,
                country_code=country,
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


def fetch_lever_board(
    site: str,
    label: str = "",
    client: httpx.Client | None = None,
    timeout: float = 20.0,
) -> list[CollectedJob]:
    """Fetch public postings from a Lever board via HTTP GET."""
    url = f"https://api.lever.co/v0/postings/{site}?mode=json"
    own = client is None
    http = client or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
    try:
        resp = http.get(url)
        resp.raise_for_status()
        data = resp.json()
        return parse_lever_payload(data if isinstance(data, list) else [], site=site, label=label)
    finally:
        if own:
            http.close()
