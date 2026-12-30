"""SmartRecruiters public postings API collector (HTTP GET only, paginated, with detail enrichment)."""

from __future__ import annotations

from typing import Any

import httpx

from app.collectors.base import CollectedJob, passes_title_prefilter
from app.config import USER_AGENT
from app.engine.normalize import (
    detect_work_mode,
    html_to_plain_text,
    parse_flexible_date,
    parse_salary_text,
)


def parse_smartrecruiters_item(
    item: dict[str, Any],
    company_id: str,
    label: str = "",
    detail: dict[str, Any] | None = None,
) -> CollectedJob | None:
    """Build a CollectedJob from SmartRecruiters list item plus optional detail payload."""
    pid = str(item.get("id") or "")
    title = str(item.get("name") or "").strip()
    if not pid or not title:
        return None

    comp_obj = item.get("company") or {}
    company = str(comp_obj.get("name") or label or company_id).strip()
    loc_obj = item.get("location") or {}
    loc_parts = [
        str(loc_obj.get("city") or "").strip(),
        str(loc_obj.get("region") or "").strip(),
        str(loc_obj.get("country") or "").upper().strip(),
    ]
    location = ", ".join(p for p in loc_parts if p)
    country = str(loc_obj.get("country") or "").strip()

    if loc_obj.get("remote") is True:
        work_mode = "remote"
    elif loc_obj.get("hybrid") is True:
        work_mode = "hybrid"
    else:
        work_mode = "unknown"

    desc = ""
    url = f"https://jobs.smartrecruiters.com/{company_id}/{pid}"
    if detail:
        url = str(detail.get("postingUrl") or detail.get("applyUrl") or url)
        sections = (detail.get("jobAd") or {}).get("sections") or {}
        parts = []
        for sec_key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
            sec = sections.get(sec_key)
            if isinstance(sec, dict):
                stitle = str(sec.get("title") or "").strip()
                stext = html_to_plain_text(str(sec.get("text") or ""))
                if stitle:
                    parts.append(stitle)
                if stext:
                    parts.append(stext)
        desc = "\n\n".join(p for p in parts if p)

    if work_mode == "unknown":
        work_mode = detect_work_mode(location, desc)

    sal_min: float | None = None
    sal_max: float | None = None
    sal_period = "unknown"
    sal_currency = "GBP"
    if desc:
        ps = parse_salary_text(desc)
        if ps.min_amount or ps.max_amount:
            sal_min = ps.min_amount
            sal_max = ps.max_amount
            sal_period = ps.period
            sal_currency = ps.currency

    posted = parse_flexible_date(str(item.get("releasedDate") or "")).iso
    return CollectedJob(
        source=f"smartrecruiters:{company_id}",
        source_job_id=pid,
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
        description=desc,
        posted_date=posted,
    )


def fetch_smartrecruiters_board(
    company_id: str,
    label: str = "",
    uk_only: bool = True,
    prefilter_cfg: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
    timeout: float = 20.0,
    max_pages: int = 5,
    max_details: int = 25,
) -> list[CollectedJob]:
    """Fetch paginated SmartRecruiters postings via HTTP GET and fetch detail payloads for matching roles."""
    own = client is None
    http = client or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})
    items: list[dict[str, Any]] = []
    limit = 100
    try:
        for page in range(max_pages):
            params: dict[str, Any] = {"limit": limit, "offset": page * limit}
            if uk_only:
                params["country"] = "gb"
            url = f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings"
            resp = http.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("content") or []
            items.extend(batch)
            total = int(data.get("totalFound") or len(items))
            if not batch or len(items) >= total:
                break

        jobs_out: list[CollectedJob] = []
        details_fetched = 0
        for item in items:
            title = str(item.get("name") or "")
            detail: dict[str, Any] | None = None
            # Only spend detail GET calls on postings that pass the title prefilter
            if details_fetched < max_details and passes_title_prefilter(title, prefilter_cfg or {}):
                pid = str(item.get("id") or "")
                if pid:
                    try:
                        d_resp = http.get(
                            f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings/{pid}"
                        )
                        if d_resp.status_code == 200:
                            detail = d_resp.json()
                            details_fetched += 1
                    except httpx.HTTPError:
                        pass
            job = parse_smartrecruiters_item(item, company_id=company_id, label=label, detail=detail)
            if job is not None:
                jobs_out.append(job)
        return jobs_out
    finally:
        if own:
            http.close()
