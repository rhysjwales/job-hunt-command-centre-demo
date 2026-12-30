"""Ashby public posting API collector (HTTP GET only)."""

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


def parse_ashby_payload(payload: dict[str, Any], name: str, label: str = "") -> list[CollectedJob]:
    """Parse JSON from Ashby posting-api into CollectedJob objects."""
    jobs_out: list[CollectedJob] = []
    for item in payload.get("jobs", []):
        job_id = str(item.get("id") or "")
        title = str(item.get("title") or "").strip()
        if not job_id or not title:
            continue

        url = str(item.get("jobUrl") or item.get("applyUrl") or f"https://jobs.ashbyhq.com/{name}/{job_id}")
        company = (label or name).strip()

        loc_parts = [str(item.get("location") or "").strip()]
        for sec in item.get("secondaryLocations") or []:
            if isinstance(sec, dict) and sec.get("location"):
                loc_parts.append(str(sec["location"]).strip())
        location = "; ".join(p for p in loc_parts if p)

        addr = (item.get("address") or {}).get("postalAddress") or {}
        country_raw = str(addr.get("addressCountry") or "").strip()
        country_code = (
            "GB" if country_raw.lower() in ("united kingdom", "uk", "gb", "great britain") else country_raw
        )

        desc = str(item.get("descriptionPlain") or "").strip()
        if not desc and item.get("descriptionHtml"):
            desc = html_to_plain_text(str(item["descriptionHtml"]))

        wp = str(item.get("workplaceType") or "").strip().lower()
        if wp in ("remote", "hybrid", "onsite"):
            work_mode = wp
        elif wp == "on-site":
            work_mode = "onsite"
        elif item.get("isRemote") is True and not wp:
            work_mode = "remote"
        else:
            work_mode = detect_work_mode(location, desc)

        sal_min: float | None = None
        sal_max: float | None = None
        sal_period = "unknown"
        sal_currency = "GBP"
        sal_raw = ""
        comp = item.get("compensation") or {}
        if isinstance(comp, dict):
            summary = str(
                comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary") or ""
            )
            if summary:
                sal_raw = summary
                parsed_c = parse_salary_text(summary)
                sal_min = parsed_c.min_amount
                sal_max = parsed_c.max_amount
                sal_period = parsed_c.period
                sal_currency = parsed_c.currency
            for comp_item in comp.get("summaryComponents") or []:
                if isinstance(comp_item, dict) and comp_item.get("compensationType") == "Salary":
                    if isinstance(comp_item.get("minValue"), (int, float)):
                        sal_min = float(comp_item["minValue"])
                    if isinstance(comp_item.get("maxValue"), (int, float)):
                        sal_max = float(comp_item["maxValue"])
                    sal_currency = str(comp_item.get("currencyCode") or sal_currency)
                    sal_period = infer_salary_period(sal_min, sal_max)
                    break

        if sal_min is None and sal_max is None and desc:
            parsed_d = parse_salary_text(desc)
            if parsed_d.min_amount or parsed_d.max_amount:
                sal_min = parsed_d.min_amount
                sal_max = parsed_d.max_amount
                sal_period = parsed_d.period
                sal_currency = parsed_d.currency

        posted = parse_flexible_date(str(item.get("publishedAt") or "")).iso
        jobs_out.append(
            CollectedJob(
                source=f"ashby:{name}",
                source_job_id=job_id,
                url=url,
                title=title,
                company=company,
                location=location,
                country_code=country_code,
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


def fetch_ashby_board(
    name: str,
    label: str = "",
    client: httpx.Client | None = None,
    timeout: float = 20.0,
) -> list[CollectedJob]:
    """Fetch public postings from an Ashby board via HTTP GET."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{name}?includeCompensation=true"
    own = client is None
    http = client or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
    try:
        resp = http.get(url)
        resp.raise_for_status()
        return parse_ashby_payload(resp.json(), name=name, label=label)
    finally:
        if own:
            http.close()
