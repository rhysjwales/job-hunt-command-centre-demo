"""Job Search Hub (v3.0): search profiles, board deep links, bot prompt studio, paste importer and ingest."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx

from app.collectors.base import CollectedJob, upsert_collected_job
from app.config import Settings, get_settings, load_profile
from app.db import utc_now_iso
from app.engine.dedupe import find_duplicate_for_job
from app.engine.normalize import (
    clean_generated_text,
    employers_match,
    html_to_plain_text,
    normalise_company,
    normalise_title,
    parse_salary_text,
)
from app.engine.resolver import canonicalise_url
from app.engine.scorer import (
    job_score_fingerprint,
    score_job_dict,
    score_job_with_gemini_fallback,
    should_use_gemini_scoring,
)

TAILNET_BASE_URL = "http://127.0.0.1:8080"

TARGET_SALARY = "GBP 32,000 to 60,000 permanent (contract benchmark about GBP 400/day)"
TARGET_LOCATIONS = "South Wales (Riverdale, Cardiff, Newport), Bristol, or remote UK"
TARGET_FOCUS = (
    "UK IAM / identity and access management (Microsoft Entra ID, SailPoint, IGA, access governance), "
    "AI and cyber security governance, business or systems analyst, application support and IT analyst roles"
)

DEFAULT_PROFILES: tuple[dict[str, Any], ...] = (
    {
        "name": "IAM Analyst and Governance",
        "keywords": "IAM analyst identity governance",
        "location": "Cardiff",
        "salary_min": 30000,
        "remote_only": 0,
    },
    {
        "name": "Entra ID and Access Management",
        "keywords": "Entra ID access management",
        "location": "South Wales",
        "salary_min": 30000,
        "remote_only": 0,
    },
    {
        "name": "SailPoint and IGA",
        "keywords": "SailPoint IGA",
        "location": "United Kingdom",
        "salary_min": 35000,
        "remote_only": 0,
    },
    {
        "name": "AI and Cyber Governance",
        "keywords": "AI governance cyber security governance",
        "location": "Bristol",
        "salary_min": 30000,
        "remote_only": 0,
    },
    {
        "name": "Remote UK IAM",
        "keywords": "identity access management",
        "location": "Remote",
        "salary_min": 30000,
        "remote_only": 1,
    },
    {
        "name": "Business or Systems Analyst",
        "keywords": "business analyst systems analyst",
        "location": "Riverdale",
        "salary_min": 30000,
        "remote_only": 0,
    },
)

BROAD_DEFAULT_PROFILES: tuple[dict[str, Any], ...] = (
    {
        "name": "Broad UK IT, Cloud & Security (Remote / South Wales)",
        "keywords": "IT OR cloud OR security OR infrastructure OR systems OR support",
        "location": "Remote",
        "salary_min": None,
        "remote_only": 1,
    },
    {
        "name": "Wide Open Remote Tech & Public Sector",
        "keywords": "jobs",
        "location": "United Kingdom",
        "salary_min": None,
        "remote_only": 0,
    },
)

FEED_KEYWORDS: tuple[str, ...] = (
    "iam",
    "identity",
    "access management",
    "entra",
    "azure ad",
    "sailpoint",
    "iga",
    "governance",
    "cyber",
    "security",
    "compliance",
    "risk",
    "analyst",
    "support",
    "grc",
    "audit",
)


def _slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (text or "").lower())).strip("-")


def board_links(
    keywords: str, location: str, salary_min: int | None = None, remote_only: bool = False
) -> list[dict[str, str]]:
    """Build one-click UK job board search deep links for a keyword and location pair."""
    kw = (keywords or "").strip()
    loc = (location or "").strip()
    q = quote_plus(kw)
    lq = quote_plus(loc)
    kw_slug = _slug(kw) or "jobs"
    loc_slug = _slug(loc)
    sal = int(salary_min or 0)
    reed_loc = f"-in-{loc_slug}" if loc_slug and not remote_only else ""
    path_loc = f"/in-{loc_slug}" if loc_slug and not remote_only else ""
    return [
        {
            "board": "LinkedIn",
            "url": f"https://www.linkedin.com/jobs/search/?keywords={q}&location={lq or 'United%20Kingdom'}"
            + ("&f_WT=2" if remote_only else ""),
        },
        {
            "board": "Reed",
            "url": f"https://www.reed.co.uk/jobs/{kw_slug}-jobs{reed_loc}"
            + (f"?salaryfrom={sal}" if sal else ""),
        },
        {
            "board": "CWJobs",
            "url": f"https://www.cwjobs.co.uk/jobs/{kw_slug}{path_loc}"
            + (f"?salary={sal}&salarytypeid=1" if sal else ""),
        },
        {
            "board": "Totaljobs",
            "url": f"https://www.totaljobs.com/jobs/{kw_slug}{path_loc}" + (f"?salary={sal}" if sal else ""),
        },
        {
            "board": "Indeed UK",
            "url": f"https://uk.indeed.com/jobs?q={q}&l={lq}" + (f"&salary={sal}" if sal else ""),
        },
        {
            "board": "Civil Service Jobs",
            "url": f"https://www.civilservicejobs.service.gov.uk/csr/index.cgi?SID=&keywords={q}",
        },
        {
            "board": "NHS Jobs",
            "url": f"https://www.jobs.nhs.uk/candidate/search/results?keyword={q}&location={lq}",
        },
        {
            "board": "Welcome to the Jungle",
            "url": f"https://www.welcometothejungle.com/en/jobs?query={q}"
            + ("&remote=true" if remote_only else ""),
        },
    ]


# ==================== SAVED SEARCHES ====================


def list_saved_searches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM saved_searches ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def save_search(
    conn: sqlite3.Connection,
    name: str,
    keywords: str,
    location: str = "",
    salary_min: int | None = None,
    remote_only: bool = False,
    notes: str = "",
    search_id: int | None = None,
) -> int:
    now = utc_now_iso()
    if search_id:
        conn.execute(
            """
            UPDATE saved_searches
            SET name = ?, keywords = ?, location = ?, salary_min = ?, remote_only = ?, notes = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                name.strip(),
                keywords.strip(),
                location.strip(),
                salary_min,
                int(remote_only),
                notes.strip(),
                now,
                search_id,
            ),
        )
        return search_id
    cur = conn.execute(
        """
        INSERT INTO saved_searches (name, keywords, location, salary_min, remote_only, notes, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            name.strip(),
            keywords.strip(),
            location.strip(),
            salary_min,
            int(remote_only),
            notes.strip(),
            now,
            now,
        ),
    )
    return int(cur.lastrowid or 0)


def delete_saved_search(conn: sqlite3.Connection, search_id: int) -> None:
    conn.execute("DELETE FROM saved_searches WHERE id = ?", (search_id,))


def seed_default_searches(conn: sqlite3.Connection) -> None:
    count = int(conn.execute("SELECT COUNT(*) FROM saved_searches").fetchone()[0])
    if count:
        _seed_broad_searches(conn)
        return
    seeded = conn.execute("SELECT COUNT(*) FROM search_import_runs WHERE channel = 'seed'").fetchone()[0]
    if seeded:
        return
    for p in DEFAULT_PROFILES:
        save_search(
            conn,
            name=str(p["name"]),
            keywords=str(p["keywords"]),
            location=str(p["location"]),
            salary_min=int(p["salary_min"]),
            remote_only=bool(p["remote_only"]),
        )
    conn.execute(
        "INSERT INTO search_import_runs (channel, source, message, created_at) VALUES ('seed', 'defaults', 'Default search profiles created', ?)",
        (utc_now_iso(),),
    )
    _seed_broad_searches(conn)


def _seed_broad_searches(conn: sqlite3.Connection) -> None:
    """Add the broad default search profiles once, without restoring ones Alex deletes later."""
    seeded = conn.execute("SELECT COUNT(*) FROM search_import_runs WHERE channel = 'seed_broad'").fetchone()[
        0
    ]
    if seeded:
        return
    existing = {str(r["name"]).strip().lower() for r in conn.execute("SELECT name FROM saved_searches")}
    for p in BROAD_DEFAULT_PROFILES:
        if str(p["name"]).strip().lower() in existing:
            continue
        save_search(
            conn,
            name=str(p["name"]),
            keywords=str(p["keywords"]),
            location=str(p["location"]),
            salary_min=p["salary_min"],
            remote_only=bool(p["remote_only"]),
        )
    conn.execute(
        "INSERT INTO search_import_runs (channel, source, message, created_at) VALUES ('seed_broad', 'defaults', 'Broad default search profiles created', ?)",
        (utc_now_iso(),),
    )


# ==================== PROMPT STUDIO ====================


def tracker_context(conn: sqlite3.Connection) -> dict[str, Any]:
    """Collect live tracker context for bot prompts: applied companies, pipeline counts, shortlist."""
    outcome_counts = {
        str(r["outcome_category"]): int(r["n"])
        for r in conn.execute(
            "SELECT outcome_category, COUNT(*) AS n FROM applications GROUP BY outcome_category"
        )
    }
    companies = [
        str(r["employer"]).strip()
        for r in conn.execute(
            "SELECT DISTINCT employer FROM applications WHERE employer != '' ORDER BY employer COLLATE NOCASE"
        ).fetchall()
    ]
    applied_pairs = [
        f"{r['employer']} - {r['role']}"
        for r in conn.execute(
            "SELECT employer, role FROM applications ORDER BY employer COLLATE NOCASE"
        ).fetchall()
    ]
    list_counts = {
        str(r["list_type"]): int(r["n"])
        for r in conn.execute("SELECT list_type, COUNT(*) AS n FROM tracker_items GROUP BY list_type")
    }
    shortlist_pairs = [
        f"{r['employer']} - {r['role']}"
        for r in conn.execute(
            "SELECT employer, role FROM tracker_items WHERE list_type = 'shortlist' ORDER BY id DESC LIMIT 80"
        ).fetchall()
    ]
    not_applying_pairs = [
        f"{r['employer']} - {r['role']}"
        for r in conn.execute(
            "SELECT employer, role FROM tracker_items WHERE list_type = 'not_applying' ORDER BY id DESC LIMIT 400"
        ).fetchall()
    ]
    jobs_inbox = int(conn.execute("SELECT COUNT(*) FROM jobs WHERE user_status != 'dismissed'").fetchone()[0])
    return {
        "total_applications": sum(outcome_counts.values()),
        "outcome_counts": outcome_counts,
        "applied_companies": companies,
        "applied_pairs": applied_pairs,
        "shortlist_count": list_counts.get("shortlist", 0),
        "not_applying_count": list_counts.get("not_applying", 0),
        "shortlist_pairs": shortlist_pairs,
        "not_applying_pairs": not_applying_pairs,
        "jobs_in_triage": jobs_inbox,
    }


def build_search_prompt(
    conn: sqlite3.Connection,
    assistant: str = "gemini",
    output_format: str = "json",
    focus: str = "",
    max_results: int = 15,
    settings: Settings | None = None,
) -> str:
    """Build a context-aware, copyable job search prompt for Gemini chats or an external assistant."""
    ctx = tracker_context(conn)
    profile = load_profile(settings or get_settings())
    titles = [str(t) for t in (profile.get("targets", {}) or {}).get("preferred_titles", [])][:12]
    is_grok = assistant == "grok"
    who = "a search assistant"
    oc = ctx["outcome_counts"]
    active = oc.get("awaiting", 0) + oc.get("no_response", 0)
    progressing = oc.get("in_progress", 0) + oc.get("interview", 0)

    if output_format == "markdown":
        fmt_block = (
            "Return ONLY a table with this exact header row, one role per row:\n"
            "| Title | Company | Location | Salary | URL | Source | Notes |\n"
            "|---|---|---|---|---|---|---|"
        )
    else:
        fmt_block = (
            "Return ONLY a plain list, one role per block, with these lines:\n"
            "Title:\n"
            "Company:\n"
            "Location:\n"
            "Salary:\n"
            "URL:\n"
            "Source:\n"
            "Notes:"
        )

    lines = [
        f"You are helping Alex Morgan, {who}, find new UK job leads.",
        "",
        "TARGET",
        f"- Role focus: {focus.strip() or TARGET_FOCUS}",
        f"- Preferred titles: {', '.join(titles) if titles else 'IAM Analyst, AI Governance Analyst, Business Analyst'}",
        f"- Salary: {TARGET_SALARY}",
        f"- Location: {TARGET_LOCATIONS}",
        "- Seniority: mid-level. Permanent preferred; contracts considered around the day-rate benchmark.",
        "",
        "CURRENT APPLICATIONS",
        f"- Total applications tracked: {ctx['total_applications']}",
        f"- Awaiting reply or no response: {active}",
        f"- In progress or interview: {progressing}",
        f"- Offers: {oc.get('offer', 0)}; Rejected: {oc.get('rejected', 0)}",
        f"- Shortlist: {ctx['shortlist_count']}; Not applying: {ctx['not_applying_count']}",
        "",
        "SKIP DUPLICATES: do NOT suggest a role Alex has already applied to, shortlisted, or marked Not Applying.",
        "Companies already applied to: " + ("; ".join(ctx["applied_companies"]) or "none recorded"),
        "",
        "Already applied roles (employer - role):",
    ]
    lines.extend(f"- {p}" for p in ctx["applied_pairs"])
    if ctx["shortlist_pairs"]:
        lines.append("")
        lines.append("Already shortlisted (skip these too):")
        lines.extend(f"- {p}" for p in ctx["shortlist_pairs"])
    if ctx["not_applying_pairs"]:
        lines.append("")
        lines.append("Previously marked Not Applying (skip these):")
        lines.extend(f"- {p}" for p in ctx["not_applying_pairs"])
    lines.extend(
        [
            "",
            "TASK",
            f"- Find up to {max_results} currently open UK vacancies matching the target above, posted recently.",
            "- Prefer LinkedIn, Reed, CWJobs, Totaljobs, Indeed UK, Civil Service Jobs, NHS Jobs and employer career sites.",
            "- Only include roles you can link to with a real URL. Do not invent salaries; leave salary blank if unknown.",
            "- Add a short note on fit (for example IAM tooling, governance angle, commute from Riverdale).",
            "",
            "OUTPUT FORMAT",
            fmt_block,
            "",
            "Alex will paste your reply into the job hunt app, so keep the format exact.",
        ]
    )
    return clean_generated_text("\n".join(lines))


# ==================== PASTE PARSING ====================


@dataclass
class LeadIn:
    title: str = ""
    company: str = ""
    location: str = ""
    salary: str = ""
    url: str = ""
    source: str = ""
    notes: str = ""
    description: str = ""
    posted_date: str | None = None


_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "title": ("title", "role", "job_title", "job title", "jobtitle", "position", "job", "vacancy"),
    "company": ("company", "employer", "organisation", "organization", "company_name", "company name"),
    "location": ("location", "location_work_pattern", "location / work pattern", "place", "city", "where"),
    "salary": ("salary", "pay", "type / pay", "type_pay", "salary_raw", "compensation", "rate"),
    "url": ("url", "link", "job_url", "apply_url", "canonical_url", "href", "job link"),
    "source": ("source", "board", "job board", "source_board", "via", "found via", "site"),
    "notes": ("notes", "note", "fit", "reason", "why", "comment", "comments", "summary"),
}

_URL_RE = re.compile(r"https?://[^\s<>|)\]\"']+")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_SALARY_RE = re.compile(
    r"(?:£|GBP\s?)\s?\d[\d,.]*\s*(?:k)?(?:\s*(?:-|to)\s*(?:£|GBP\s?)?\s?\d[\d,.]*\s*(?:k)?)?"
    r"(?:\s*(?:per|/|a)\s*(?:annum|year|day|hour|yr|pa))?",
    re.IGNORECASE,
)
_LABEL_RE = re.compile(
    r"(?im)^\s*[-*]?\s*\**\s*(title|role|job title|position|company|employer|organisation|location|salary|pay|url|link|source|board|notes?|fit)\s*\**\s*:\s*(.+?)\s*$"
)


def _clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).strip()
    text = _MD_LINK_RE.sub(r"\1", text)
    text = text.replace("**", "").replace("`", "").strip()
    return clean_generated_text(text)


def _lead_from_mapping(obj: dict[str, Any]) -> LeadIn:
    low = {str(k).strip().lower().replace("_", " "): v for k, v in obj.items()}
    low.update({str(k).strip().lower(): v for k, v in obj.items()})
    out: dict[str, str] = {}
    for field, aliases in _KEY_ALIASES.items():
        for a in aliases:
            if a in low and low[a] not in (None, ""):
                out[field] = _clean(low[a])
                break
    lead = LeadIn(**out)
    if lead.url:
        m = _URL_RE.search(lead.url)
        lead.url = m.group(0).rstrip(".,;") if m else ""
    desc = obj.get("description")
    if desc:
        lead.description = _clean(desc)[:4000]
    posted = obj.get("posted_date") or obj.get("posted") or obj.get("date_posted")
    if posted:
        lead.posted_date = str(posted)[:10]
    return lead


def _json_candidates(text: str) -> list[Any]:
    found: list[Any] = []
    blocks = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    for chunk in [*blocks, text]:
        chunk = chunk.strip()
        starts = [i for i in (chunk.find("{"), chunk.find("[")) if i >= 0]
        if not starts:
            continue
        start = min(starts)
        decoder = json.JSONDecoder()
        try:
            obj, _end = decoder.raw_decode(chunk[start:])
            found.append(obj)
            break
        except json.JSONDecodeError:
            continue
    return found


def _leads_from_json(data: Any) -> list[LeadIn]:
    if isinstance(data, dict):
        for key in ("jobs", "leads", "results", "roles", "items", "vacancies"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        return []
    leads: list[LeadIn] = []
    for item in data:
        if isinstance(item, dict):
            leads.append(_lead_from_mapping(item))
        elif isinstance(item, str):
            leads.extend(parse_lines_block(item))
    return leads


def _split_md_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def parse_markdown_tables(text: str) -> list[LeadIn]:
    leads: list[LeadIn] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "|" in line and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            headers = [h.lower().replace("*", "").strip() for h in _split_md_row(line)]
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                cells = _split_md_row(lines[j])
                mapping: dict[str, Any] = dict(zip(headers, cells, strict=False))
                lead = _lead_from_mapping(mapping)
                if not lead.url:
                    m = _URL_RE.search(lines[j])
                    if m:
                        lead.url = m.group(0).rstrip(".,;")
                if lead.title or lead.url:
                    leads.append(lead)
                j += 1
            i = j
            continue
        i += 1
    return leads


def _title_from_url(url: str) -> str:
    try:
        path = urlparse(url).path
    except ValueError:
        return ""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return ""
    slug = parts[-1]
    if re.fullmatch(r"[\d\-]+", slug) and len(parts) > 1:
        slug = parts[-2]
    slug = re.sub(r"\.(html?|aspx?|php)$", "", slug)
    words = re.sub(r"[-_]+\s*|[-_]+", " ", slug).strip()
    return words.title() if words and not words.isdigit() else ""


def _parse_labelled(block: str) -> LeadIn | None:
    mapping: dict[str, str] = {}
    for m in _LABEL_RE.finditer(block):
        mapping[m.group(1).lower()] = m.group(2)
    if any(k in mapping for k in ("title", "role", "job title", "position")):
        lead = _lead_from_mapping(mapping)
        if not lead.url:
            m2 = _URL_RE.search(block)
            if m2:
                lead.url = m2.group(0).rstrip(".,;")
        return lead
    return None


def _parse_bullet_line(line: str) -> LeadIn | None:
    raw = re.sub(r"^\s*(?:[-*+\u2022]|\d+[.)])\s+", "", line.strip()).strip()
    if not raw:
        return None
    url = ""
    m = _URL_RE.search(raw)
    if m:
        url = m.group(0).rstrip(".,;")
    md_link = _MD_LINK_RE.search(raw)
    link_text = md_link.group(1) if md_link else ""
    text = _MD_LINK_RE.sub(lambda mm: mm.group(1), raw)
    text = _URL_RE.sub("", text)
    text = text.replace("**", "").strip(" -|:,")
    salary = ""
    sm = _SALARY_RE.search(text)
    if sm:
        salary = sm.group(0).strip()
    if not text and url:
        return LeadIn(title=_title_from_url(url) or url, url=url, salary=salary)
    parts = [
        p.strip(" ()")
        for p in re.split(r"\s+\|\s+|\s+[\u2013\u2014]\s+|\s+-\s+|\t+|;\s+", text)
        if p.strip(" ()")
    ]
    lead = LeadIn(url=url, salary=salary)
    rest: list[str] = []
    if len(parts) >= 2:
        lead.title = parts[0]
        lead.company = parts[1]
        rest = parts[2:]
    else:
        at = re.split(r"\s+(?:at|@)\s+", text, maxsplit=1)
        if len(at) == 2:
            lead.title = at[0].strip()
            comp_bits = [b.strip() for b in at[1].split(",")]
            lead.company = comp_bits[0]
            rest = comp_bits[1:]
        else:
            lead.title = link_text or text
    leftovers: list[str] = []
    for p in rest:
        if salary and salary in p:
            continue
        if not lead.location and len(p) < 60:
            lead.location = p
        else:
            leftovers.append(p)
    if leftovers:
        lead.notes = "; ".join(leftovers)
    lead.title = _clean(lead.title)
    lead.company = _clean(lead.company)
    lead.location = _clean(lead.location)
    return lead


def parse_lines_block(text: str) -> list[LeadIn]:
    leads: list[LeadIn] = []
    blocks = re.split(r"\n\s*\n", text)
    for block in blocks:
        labelled = _parse_labelled(block)
        if labelled is not None:
            leads.append(labelled)
            continue
        for line in block.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or set(s) <= set("|:- "):
                continue
            if s.endswith(":") and not _URL_RE.search(s):
                continue
                continue
            lead = _parse_bullet_line(s)
            if lead is not None and (lead.title or lead.url):
                leads.append(lead)
    return leads


def parse_pasted_leads(text: str) -> tuple[list[LeadIn], str]:
    """Parse pasted Gemini / Grok Bot output (JSON, Markdown table, bullets, labelled blocks, URLs)."""
    raw = (text or "").strip()
    if not raw:
        return ([], "empty")
    for data in _json_candidates(raw):
        leads = _leads_from_json(data)
        if leads:
            return (leads, "json")
    table = parse_markdown_tables(raw)
    if table:
        return (table, "markdown_table")
    return (parse_lines_block(raw), "lines")


# ==================== INGEST ====================


def _stable_source_job_id(lead: LeadIn) -> str:
    basis = (
        canonicalise_url(lead.url)
        if lead.url
        else f"{normalise_company(lead.company)}|{normalise_title(lead.title)}"
    )
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]


def normalise_source_label(source: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (source or "").strip().lower()).strip("_")
    return s or "bot_ingest"


def _existing_job_for_lead(
    conn: sqlite3.Connection,
    title: str,
    company: str,
    canon: str,
    url: str,
) -> sqlite3.Row | None:
    """Find an existing job by canonical URL, or by the same employer and title."""
    if canon:
        existing = conn.execute(
            "SELECT id FROM jobs WHERE (canonical_url = ? OR url = ?) LIMIT 1", (canon, url)
        ).fetchone()
        if existing is not None:
            return existing
    title_norm = normalise_title(title)
    if not title_norm or not (company or "").strip():
        return None
    for row in conn.execute("SELECT id, company, title, title_norm FROM jobs").fetchall():
        row_title = str(row["title_norm"] or normalise_title(str(row["title"] or "")))
        if row_title == title_norm and employers_match(company, str(row["company"] or "")):
            return row
    return None


def _lead_matches_tracker(conn: sqlite3.Connection, title: str, company: str) -> str:
    """Secondary duplicate check against applications and tracker lists by employer and role."""
    role = normalise_title(title)
    if not (company or "").strip() or not role:
        return ""
    for r in conn.execute("SELECT employer, role, role_norm FROM applications").fetchall():
        row_role = str(r["role_norm"] or normalise_title(str(r["role"] or "")))
        if row_role == role and employers_match(company, str(r["employer"] or "")):
            return "duplicate_applied"
    for r in conn.execute("SELECT list_type, employer, role, role_norm FROM tracker_items").fetchall():
        row_role = str(r["role_norm"] or normalise_title(str(r["role"] or "")))
        if row_role == role and employers_match(company, str(r["employer"] or "")):
            return "duplicate_shortlist" if r["list_type"] == "shortlist" else "duplicate_not_applying"
    return ""


def ingest_leads(
    conn: sqlite3.Connection,
    leads: list[LeadIn],
    source: str = "paste",
    channel: str = "paste",
    settings: Settings | None = None,
    use_gemini: bool | None = None,
) -> dict[str, Any]:
    """Deduplicate, insert and score job leads into Jobs triage. Imports are not shortlisted."""
    s = settings or get_settings()
    want_gemini = should_use_gemini_scoring(s, use_gemini=use_gemini)
    src_label = normalise_source_label(source)
    results: list[dict[str, Any]] = []
    inserted = duplicates = invalid = 0
    seen_batch: set[str] = set()

    for lead in leads:
        title = (lead.title or "").strip()
        company = (lead.company or "").strip()
        if not title and lead.url:
            title = _title_from_url(lead.url)
        if not title:
            invalid += 1
            results.append(
                {"title": "", "company": company, "status": "invalid", "reason": "Missing job title"}
            )
            continue
        if not company:
            company = "Unknown employer"

        canon = canonicalise_url(lead.url) if lead.url else ""
        batch_key = canon or f"{normalise_company(company)}|{normalise_title(title)}"
        if batch_key in seen_batch:
            duplicates += 1
            results.append(
                {
                    "title": title,
                    "company": company,
                    "status": "duplicate",
                    "reason": "Repeated within this batch",
                }
            )
            continue
        seen_batch.add(batch_key)

        source_job_id = _stable_source_job_id(LeadIn(title=title, company=company, url=lead.url))
        existing = _existing_job_for_lead(conn, title, company, canon, lead.url)
        if existing is not None:
            duplicates += 1
            results.append(
                {
                    "title": title,
                    "company": company,
                    "status": "duplicate",
                    "reason": f"Already in Jobs triage (#{existing['id']})",
                    "job_id": int(existing["id"]),
                }
            )
            continue

        match = find_duplicate_for_job(
            conn=conn,
            job_id=None,
            title=title,
            company=company,
            location=lead.location,
            url=lead.url,
            source_job_id=source_job_id,
            source=src_label,
        )
        dup_status = match.status if match.status != "new" else _lead_matches_tracker(conn, title, company)
        if dup_status:
            duplicates += 1
            label = match.match_label if match.status != "new" else "same employer and role already tracked"
            results.append(
                {
                    "title": title,
                    "company": company,
                    "status": "duplicate",
                    "reason": f"{dup_status.replace('_', ' ')}: {label}".strip(),
                }
            )
            continue

        salary = parse_salary_text(lead.salary) if lead.salary else None
        description = lead.description or lead.notes
        job = CollectedJob(
            source=src_label,
            source_job_id=source_job_id,
            url=lead.url or "",
            title=title,
            company=company,
            location=lead.location,
            salary_min=salary.min_amount if salary else None,
            salary_max=salary.max_amount if salary else None,
            salary_period=salary.period if salary else "unknown",
            salary_currency=salary.currency if salary else "GBP",
            salary_raw=lead.salary,
            description=description,
            posted_date=lead.posted_date,
        )
        upsert_collected_job(conn, job)
        row = conn.execute(
            "SELECT id FROM jobs WHERE source = ? AND source_job_id = ?", (src_label, source_job_id)
        ).fetchone()
        job_id = int(row["id"])
        # Imports land as new collected jobs. Alex shortlists them himself.
        conn.execute("UPDATE jobs SET user_status = 'inbox', kanban_stage = '' WHERE id = ?", (job_id,))

        job_row = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        gem_payload: dict[str, Any] | None = None
        if want_gemini:
            res, gem_payload = score_job_with_gemini_fallback(conn, job_row, settings=s)
        else:
            res = score_job_dict(job_row, settings=s)
        conn.execute(
            """
            UPDATE jobs SET fit_score = ?, recommendation = ?, role_family = ?, reasons_json = ?,
                red_flags_json = ?, matched_keywords_json = ?, missing_keywords_json = ?,
                gemini_json = COALESCE(?, gemini_json), scoring_method = ?, scored_at = ?,
                score_fingerprint = ?
            WHERE id = ?
            """,
            (
                res.fit_score,
                res.recommendation,
                res.role_family,
                json.dumps(res.reasons),
                json.dumps([asdict(rf) for rf in res.red_flags]),
                json.dumps(res.matched_keywords),
                json.dumps(res.missing_keywords),
                json.dumps(gem_payload) if gem_payload is not None else None,
                res.scoring_method,
                utc_now_iso(),
                job_score_fingerprint(job_row),
                job_id,
            ),
        )
        conn.commit()
        inserted += 1
        results.append(
            {
                "title": title,
                "company": company,
                "status": "inserted",
                "job_id": job_id,
                "fit_score": res.fit_score,
                "recommendation": res.recommendation,
            }
        )

    summary = {
        "ok": True,
        "source": src_label,
        "channel": channel,
        "received": len(leads),
        "inserted": inserted,
        "duplicates": duplicates,
        "invalid": invalid,
        "results": results,
    }
    conn.execute(
        """
        INSERT INTO search_import_runs (channel, source, received_count, inserted_count, duplicate_count, invalid_count, message, details_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            channel,
            src_label,
            len(leads),
            inserted,
            duplicates,
            invalid,
            f"{inserted} added, {duplicates} duplicates skipped, {invalid} invalid",
            json.dumps(results[:200]),
            utc_now_iso(),
        ),
    )
    return summary


def recent_import_runs(conn: sqlite3.Connection, limit: int = 8) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM search_import_runs WHERE channel != 'seed' ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["details"] = json.loads(item.get("details_json") or "[]")
        except json.JSONDecodeError:
            item["details"] = []
        out.append(item)
    return out


def leads_from_payload(payload: Any) -> tuple[list[LeadIn], str]:
    """Normalise an ingest API payload (single job, list, or {jobs: [...]}) into leads and a source label."""
    source = "bot_ingest"
    if isinstance(payload, dict) and payload.get("source"):
        source = str(payload.get("source"))
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("text"), str)
        and not any(k in payload for k in ("jobs", "leads", "results", "title", "role"))
    ):
        leads, _fmt = parse_pasted_leads(payload["text"])
        return (leads, source)
    return (_leads_from_json(payload), source)


# ==================== PUBLIC FEEDS ====================


PUBLIC_FEEDS: tuple[dict[str, str], ...] = (
    {
        "id": "arbeitnow",
        "name": "Arbeitnow",
        "url": "https://www.arbeitnow.com/api/job-board-api",
        "kind": "json",
    },
    {"id": "remotive", "name": "Remotive", "url": "https://remotive.com/api/remote-jobs", "kind": "json"},
    {"id": "jobicy", "name": "Jobicy", "url": "https://jobicy.com/api/v2/remote-jobs", "kind": "json"},
    {"id": "remoteok", "name": "Remote OK", "url": "https://remoteok.com/api", "kind": "json"},
    {"id": "himalayas", "name": "Himalayas", "url": "https://himalayas.app/jobs/api", "kind": "json"},
    {
        "id": "wwr_devops",
        "name": "We Work Remotely (DevOps and Sysadmin)",
        "url": "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
        "kind": "rss",
    },
    {
        "id": "wwr_programming",
        "name": "We Work Remotely (Programming)",
        "url": "https://weworkremotely.com/categories/remote-programming-jobs.rss",
        "kind": "rss",
    },
)

FEED_BREADTH_CHOICES: tuple[tuple[str, str], ...] = (
    ("focused", "Focused (IAM & Security)"),
    ("broad", "Broad (All IT, Cloud, Security, Data & Tech)"),
    ("wide_open", "Wide Open (All roles, no keyword filter)"),
)

BROAD_FEED_KEYWORDS: tuple[str, ...] = (
    *FEED_KEYWORDS,
    "it",
    "infrastructure",
    "cloud",
    "azure",
    "aws",
    "m365",
    "microsoft 365",
    "intune",
    "systems",
    "engineer",
    "developer",
    "operations",
    "automation",
    "devops",
    "sre",
    "platform",
    "data",
    "product",
    "technical",
    "technology",
    "tech",
    "software",
    "network",
    "architect",
    "administrator",
    "privacy",
    "digital",
    "service desk",
    "helpdesk",
    "help desk",
)
_BROAD_FEED_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(sorted({re.escape(k) for k in BROAD_FEED_KEYWORDS}, key=len, reverse=True))
    + r")(?![a-z0-9])",
    re.I,
)


def normalise_feed_breadth(value: str | None, default: str = "broad") -> str:
    v = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    v = {"wide": "wide_open", "all": "wide_open", "broad_tech": "broad"}.get(v, v)
    return v if v in {c[0] for c in FEED_BREADTH_CHOICES} else default


def _matches_feed_keywords(title: str, tags: str = "", breadth: str = "focused") -> bool:
    breadth = normalise_feed_breadth(breadth, default="focused")
    if breadth == "wide_open":
        return True
    if breadth == "broad":
        return bool(_BROAD_FEED_RE.search(f"{title} {tags}"))
    blob = f" {title.lower()} {tags.lower()} "
    return any(k in blob for k in FEED_KEYWORDS)


def _join(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value if v)
    return str(value or "")


def _parse_rss_items(text: str) -> list[dict[str, str]]:
    from defusedxml import ElementTree as ET

    root = ET.fromstring(text)
    items: list[dict[str, str]] = []
    for it in root.iter("item"):
        row = {child.tag.split("}")[-1]: (child.text or "").strip() for child in it}
        items.append(row)
    return items


def _feed_leads(feed_id: str, resp: Any) -> list[tuple[LeadIn, bool]]:
    """Return (lead, remote flag) pairs from one feed response."""
    out: list[tuple[LeadIn, bool]] = []
    if feed_id == "arbeitnow":
        data = resp.json()
        for it in data.get("data", []) if isinstance(data, dict) else []:
            loc = str(it.get("location") or "")
            remote = bool(it.get("remote"))
            out.append(
                (
                    LeadIn(
                        title=str(it.get("title") or ""),
                        company=str(it.get("company_name") or ""),
                        location=loc + (" (remote)" if remote else ""),
                        url=str(it.get("url") or ""),
                        source="arbeitnow",
                        notes=_join(it.get("tags")),
                    ),
                    remote,
                )
            )
    elif feed_id == "remotive":
        data = resp.json()
        for it in data.get("jobs", []) if isinstance(data, dict) else []:
            req = str(it.get("candidate_required_location") or "")
            out.append(
                (
                    LeadIn(
                        title=str(it.get("title") or ""),
                        company=str(it.get("company_name") or ""),
                        location=f"Remote ({req})" if req else "Remote",
                        salary=str(it.get("salary") or ""),
                        url=str(it.get("url") or ""),
                        source="remotive",
                        notes=_join(it.get("tags")),
                    ),
                    True,
                )
            )
    elif feed_id == "jobicy":
        data = resp.json()
        for it in data.get("jobs", []) if isinstance(data, dict) else []:
            geo = str(it.get("jobGeo") or "")
            out.append(
                (
                    LeadIn(
                        title=str(it.get("jobTitle") or ""),
                        company=str(it.get("companyName") or ""),
                        location=f"Remote ({geo})" if geo else "Remote",
                        url=str(it.get("url") or ""),
                        source="jobicy",
                        notes=_join(it.get("jobIndustry")),
                    ),
                    True,
                )
            )
    elif feed_id == "remoteok":
        data = resp.json()
        for it in data if isinstance(data, list) else []:
            if not isinstance(it, dict) or not (it.get("position") or it.get("url")):
                continue
            loc = str(it.get("location") or "")
            sal = ""
            if it.get("salary_min") and it.get("salary_max"):
                sal = f"{it.get('salary_min')} - {it.get('salary_max')}"
            out.append(
                (
                    LeadIn(
                        title=str(it.get("position") or ""),
                        company=str(it.get("company") or ""),
                        location=f"Remote ({loc})" if loc else "Remote",
                        salary=sal,
                        url=str(it.get("url") or ""),
                        source="remoteok",
                        notes=_join(it.get("tags")),
                    ),
                    True,
                )
            )
    elif feed_id == "himalayas":
        data = resp.json()
        for it in data.get("jobs", []) if isinstance(data, dict) else []:
            restr = _join(it.get("locationRestrictions"))
            sal = ""
            if it.get("minSalary") and it.get("maxSalary"):
                sal = f"{it.get('currency') or ''} {it.get('minSalary')} - {it.get('maxSalary')}".strip()
            out.append(
                (
                    LeadIn(
                        title=str(it.get("title") or ""),
                        company=str(it.get("companyName") or ""),
                        location=f"Remote ({restr})" if restr else "Remote (Worldwide)",
                        salary=sal,
                        url=str(it.get("applicationLink") or it.get("guid") or ""),
                        source="himalayas",
                        notes=_join(it.get("categories")),
                    ),
                    True,
                )
            )
    elif feed_id.startswith("wwr_"):
        for row in _parse_rss_items(resp.text):
            raw_title = row.get("title", "")
            company, _, title = raw_title.partition(": ")
            if not title:
                company, title = "", raw_title
            region = row.get("region", "") or row.get("country", "")
            out.append(
                (
                    LeadIn(
                        title=html_to_plain_text(title).strip(),
                        company=company.strip(),
                        location=f"Remote ({region})" if region else "Remote",
                        url=(row.get("link") or row.get("guid") or "").split("?")[0],
                        source="weworkremotely",
                        notes=", ".join(x for x in (row.get("category", ""), row.get("skills", "")) if x),
                    ),
                    True,
                )
            )
    return out


def _feed_params(feed_id: str, location_scope: str) -> dict[str, Any] | None:
    if feed_id == "remotive":
        return {"limit": 200}
    if feed_id == "jobicy":
        return {"count": 50, "geo": "uk"} if location_scope != "anywhere" else {"count": 50}
    if feed_id == "himalayas":
        return {"limit": 50}
    return None


def pull_public_feeds(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    timeout: float = 8.0,
    breadth: str = "focused",
    location_scope: str = "uk_remote",
    feeds: list[str] | None = None,
) -> dict[str, Any]:
    """Pull no-auth public job feeds, filter by breadth and location scope, and ingest new leads.

    Direct callers that pass no breadth keep the original focused keywords. The /search UI and API
    default to broad. Each feed has its own timeout and error handling.
    """
    from app.engine.locations import location_in_scope, normalise_location_scope

    s = settings or get_settings()
    breadth = normalise_feed_breadth(breadth, default="focused")
    scope = normalise_location_scope(location_scope)
    known = {f["id"] for f in PUBLIC_FEEDS}
    if feeds is None:
        chosen = list(PUBLIC_FEEDS)
    else:
        wanted = {x for x in feeds if x in known}
        chosen = [f for f in PUBLIC_FEEDS if f["id"] in wanted]
    own = client is None
    http = client or httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "JobHuntCommandCentre/3.0 (private personal job search)"},
        follow_redirects=True,
    )
    feed_status: list[dict[str, Any]] = []
    leads_by_feed: dict[str, list[LeadIn]] = {}

    def _fetch_feed(feed: dict[str, Any]) -> tuple[str, Any, str]:
        try:
            params = _feed_params(feed["id"], scope)
            resp = http.get(feed["url"], params=params) if params else http.get(feed["url"])
            resp.raise_for_status()
            return feed["id"], resp, ""
        except Exception as exc:
            return feed["id"], None, f"{type(exc).__name__}: {str(exc)[:160]}"

    fetched: dict[str, tuple[Any, str]] = {}
    try:
        if chosen:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            workers = min(7, len(chosen))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_fetch_feed, feed) for feed in chosen]
                for fut in as_completed(futures):
                    feed_id, resp, err = fut.result()
                    fetched[feed_id] = (resp, err)
        for feed in chosen:
            status: dict[str, Any] = {
                "feed": feed["name"],
                "feed_id": feed["id"],
                "ok": False,
                "fetched": 0,
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "skipped": 0,
                "filtered": 0,
                "message": "",
            }
            resp, err = fetched.get(feed["id"], (None, "Feed was not fetched"))
            if err or resp is None:
                status["message"] = err or "Feed was not fetched"
                feed_status.append(status)
                continue
            try:
                pairs = _feed_leads(feed["id"], resp)
                kept: list[LeadIn] = []
                for lead, remote in pairs:
                    if not _matches_feed_keywords(lead.title, f"{lead.notes} {lead.company}", breadth):
                        continue
                    if not location_in_scope(lead.location, remote, scope):
                        continue
                    kept.append(lead)
                status.update(ok=True, fetched=len(pairs), matched=len(kept), filtered=len(pairs) - len(kept))
                status["message"] = "OK"
                leads_by_feed[feed["id"]] = kept
            except Exception as exc:
                status["message"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            feed_status.append(status)
    finally:
        if own:
            http.close()

    totals = {"received": 0, "inserted": 0, "duplicates": 0, "invalid": 0}
    details: list[dict[str, Any]] = []
    by_id = {f["feed_id"]: f for f in feed_status}
    for feed_id, group in leads_by_feed.items():
        source = "weworkremotely" if feed_id.startswith("wwr_") else feed_id
        res = ingest_leads(conn, group, source=source, channel="public_feed", settings=s, use_gemini=False)
        for k in totals:
            totals[k] += int(res[k])
        details.extend(res["results"])
        st = by_id[feed_id]
        st["added"] = int(res["inserted"])
        st["duplicates"] = int(res["duplicates"])
        st["skipped"] = int(res["duplicates"]) + int(res["invalid"])
    for st in feed_status:
        if st["ok"]:
            st["message"] = (
                f"OK: fetched {st['fetched']}, matched {st['matched']}, added {st['added']}, "
                f"skipped {st['skipped']} ({st['duplicates']} duplicates), filtered out {st['filtered']}"
            )
    return {
        "ok": any(f["ok"] for f in feed_status),
        "feeds": feed_status,
        "breadth": breadth,
        "location_scope": scope,
        **totals,
        "results": details,
    }
