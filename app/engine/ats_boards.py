"""Company ATS boards (Ashby and Greenhouse) for the Job Search hub.

Stores a directory of company ATS boards in the local SQLite ats_boards table, seeds the
fictional example boards, imports company careers directory CSV files, and pulls
public, no-login Ashby and Greenhouse JSON job board APIs (HTTP GET only).

Pulled postings are filtered for Alex (UK / remote / EMEA location and IAM, security,
governance and IT keywords), deduplicated against existing jobs, applications and tracker
lists, scored with the existing scoring helper and saved as new collected jobs with
source = "ats:<ats_type>:<board_slug>". Imports are not shortlisted. Nothing here touches Google Sheets.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from app.config import USER_AGENT, Settings, get_settings, load_watchlist
from app.db import utc_now_iso
from app.engine.locations import (
    DEFAULT_LOCATION_SCOPE,
    LOCATION_SCOPE_CHOICES,
    location_in_scope,
    normalise_location_scope,
)
from app.engine.normalize import html_to_plain_text, parse_flexible_date
from app.engine.search_hub import LeadIn, ingest_leads

ATS_TYPES = ("ashby", "greenhouse", "lever", "custom")
PULLABLE_TYPES = ("ashby", "greenhouse", "lever")

ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board/{slug}"
GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
LEVER_API = "https://api.lever.co/v0/postings/{slug}"
DIRECTORY_SEED_FILE = "target-company-careers-directory.csv"

SEEDED_BOARDS: tuple[tuple[str, str, str, str], ...] = ()

DEFAULT_KEYWORDS: tuple[str, ...] = (
    "iam",
    "identity",
    "access",
    "security",
    "governance",
    "entra",
    "sailpoint",
    "it",
    "systems",
    "compliance",
    "cyber",
    "platform",
    "engineering",
    "engineer",
)

_UK_TERMS = (
    "uk",
    "u.k.",
    "united kingdom",
    "great britain",
    "britain",
    "england",
    "wales",
    "scotland",
    "northern ireland",
    "london",
    "cardiff",
    "bristol",
    "riverdale",
    "newport",
    "swansea",
    "manchester",
    "birmingham",
    "edinburgh",
    "glasgow",
    "leeds",
    "reading",
    "cambridge",
    "oxford",
    "gb",
)
_EUROPE_TERMS = (
    "emea",
    "europe",
    "european",
    "eu",
    "ireland",
    "dublin",
    "netherlands",
    "amsterdam",
    "germany",
    "berlin",
    "france",
    "paris",
    "spain",
    "portugal",
    "lisbon",
    "poland",
    "estonia",
    "cet",
)
_GLOBAL_TERMS = ("worldwide", "anywhere", "global", "emea")
_REMOTE_TERMS = ("remote", "work from home", "wfh", "distributed", "home based", "home-based")
# Regions that, when named on a remote posting without any UK/Europe/global term, are not open to a UK candidate.
_OTHER_REGIONS = (
    "united states",
    "usa",
    "u.s.",
    "u.s.a",
    "us",
    "canada",
    "apac",
    "asia",
    "singapore",
    "india",
    "australia",
    "new zealand",
    "japan",
    "latam",
    "latin america",
    "brazil",
    "mexico",
    "israel",
    "south africa",
    "americas",
    "amer",
    "north america",
    "costa rica",
    "san francisco",
    "new york",
    "toronto",
    "bangalore",
    "bengaluru",
    "sydney",
    "seattle",
    "boston",
    "austin",
    "chicago",
    "dubai",
    "philippines",
)

_ASHBY_URL_RE = re.compile(r"(?:jobs|api)\.ashbyhq\.com/(?:posting-api/job-board/)?([^/?#\s\"'<>)\]]+)", re.I)
_GREENHOUSE_URL_RE = re.compile(
    r"(?:job-boards(?:\.eu)?|boards)\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([^/?#\s\"'<>)\]]+)",
    re.I,
)
_GREENHOUSE_EMBED_RE = re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([^&#\s\"'<>)\]]+)", re.I)
_LEVER_URL_RE = re.compile(r"jobs(?:\.eu)?\.lever\.co/([^/?#\s\"'<>)\]]+)", re.I)
_GH_PAREN_SLUG_RE = re.compile(r"greenhouse\s*\(\s*([a-z0-9][a-z0-9_-]{1,60})\s*[,)]", re.I)
_SLUG_OK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_RESERVED_SLUGS = {"embed", "api", "jobs", "job_board", "v1", "www"}


def _word_re(terms: tuple[str, ...] | list[str]) -> re.Pattern[str]:
    parts = sorted({re.escape(t.strip().lower()) for t in terms if t.strip()}, key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(parts) + r")(?![a-z0-9])", re.I)


_UK_RE = _word_re(_UK_TERMS)
_EUROPE_RE = _word_re(_EUROPE_TERMS)
_GLOBAL_RE = _word_re(_GLOBAL_TERMS)
_REMOTE_RE = _word_re(_REMOTE_TERMS)
_OTHER_RE = _word_re(_OTHER_REGIONS)


BROAD_KEYWORDS: tuple[str, ...] = (
    *DEFAULT_KEYWORDS,
    "infrastructure",
    "cloud",
    "azure",
    "aws",
    "m365",
    "microsoft 365",
    "intune",
    "analyst",
    "developer",
    "operations",
    "support",
    "automation",
    "devops",
    "sre",
    "data",
    "product",
    "technical",
    "technology",
    "tech",
    "software",
    "network",
    "architect",
    "administrator",
    "grc",
    "risk",
    "privacy",
    "digital",
    "it operations",
    "service desk",
)

BREADTH_CHOICES: tuple[tuple[str, str], ...] = (
    ("focused", "Focused (IAM & Security)"),
    ("broad", "Broad (All IT, Cloud, Security, Data & Tech)"),
    ("wide_open", "Wide Open (All roles, no keyword filter)"),
)
LOCATION_SCOPES = LOCATION_SCOPE_CHOICES


def normalise_breadth(value: str | None, default: str = "broad") -> str:
    v = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {"wide": "wide_open", "all": "wide_open", "open": "wide_open", "broad_tech": "broad"}
    v = aliases.get(v, v)
    return v if v in {c[0] for c in BREADTH_CHOICES} else default


def keyword_pattern(
    keywords: tuple[str, ...] | list[str] | None = None, breadth: str = "focused"
) -> re.Pattern[str]:
    if keywords:
        return _word_re(tuple(keywords))
    if normalise_breadth(breadth) == "broad":
        return _word_re(BROAD_KEYWORDS)
    return _word_re(DEFAULT_KEYWORDS)


# ==================== DETECTION ====================


def detect_board(text: str) -> tuple[str, str] | None:
    """Detect (ats_type, slug) from an Ashby, Greenhouse or Lever board URL found in text."""
    t = unquote(text or "")
    m = _ASHBY_URL_RE.search(t)
    if m and m.group(1).lower() not in _RESERVED_SLUGS:
        return "ashby", m.group(1).strip()
    m = _GREENHOUSE_EMBED_RE.search(t) or _GREENHOUSE_URL_RE.search(t)
    if m and m.group(1).lower() not in _RESERVED_SLUGS:
        return "greenhouse", m.group(1).strip()
    m = _LEVER_URL_RE.search(t)
    if m and m.group(1).lower() not in _RESERVED_SLUGS:
        return "lever", m.group(1).strip()
    return None


def board_url_for(ats_type: str, slug: str, fallback: str = "") -> str:
    if ats_type == "ashby":
        return f"https://jobs.ashbyhq.com/{slug}"
    if ats_type == "greenhouse":
        return f"https://job-boards.greenhouse.io/{slug}"
    if ats_type == "lever":
        return f"https://jobs.lever.co/{slug}"
    return fallback


def normalise_ats_type(value: str) -> str:
    v = (value or "").strip().lower()
    for t in ("ashby", "greenhouse", "lever"):
        if t in v:
            return t
    return "custom" if v else ""


# ==================== STORAGE ====================


def seed_ats_boards(conn: sqlite3.Connection) -> int:
    """Insert the 12 suggested boards if missing (idempotent, never overwrites edits)."""
    now = utc_now_iso()
    added = 0
    for company, ats_type, slug, url in SEEDED_BOARDS:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO ats_boards
                (company, ats_type, board_slug, board_url, enabled, tags, notes, last_status, created_at)
            VALUES (?, ?, ?, ?, 1, 'assistant-suggested', 'Suggested by the example configuration as an underrated board', '', ?)
            """,
            (company, ats_type, slug, url, now),
        )
        added += int(cur.rowcount or 0)
    return added


def _row_to_board(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["enabled"] = bool(d.get("enabled"))
    d["pullable"] = d.get("ats_type") in PULLABLE_TYPES
    d["link_kind"] = "Live API" if d["pullable"] else "Direct link"
    d["source_label"] = source_for_board(str(d.get("ats_type")), str(d.get("board_slug")))
    return d


def source_for_board(ats_type: str, slug: str) -> str:
    return f"ats:{ats_type}:{slug}"


def list_ats_boards(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ats_boards ORDER BY CASE ats_type WHEN 'ashby' THEN 0 WHEN 'greenhouse' THEN 1 "
        "WHEN 'lever' THEN 2 ELSE 3 END, company COLLATE NOCASE"
    ).fetchall()
    return [_row_to_board(r) for r in rows]


def get_ats_board(conn: sqlite3.Connection, board_id: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM ats_boards WHERE id = ?", (int(board_id),)).fetchone()
    return _row_to_board(r) if r else None


def _find_existing(conn: sqlite3.Connection, ats_type: str, slug: str, url: str) -> sqlite3.Row | None:
    r = conn.execute(
        "SELECT * FROM ats_boards WHERE ats_type = ? AND board_slug = ? COLLATE NOCASE", (ats_type, slug)
    ).fetchone()
    if r is None and url:
        r = conn.execute("SELECT * FROM ats_boards WHERE board_url = ? COLLATE NOCASE", (url,)).fetchone()
    return r if isinstance(r, sqlite3.Row) else None


def add_ats_board(
    conn: sqlite3.Connection,
    company: str = "",
    url: str = "",
    ats_type: str = "",
    board_slug: str = "",
    tags: str = "",
    notes: str = "",
    enabled: bool = True,
) -> dict[str, Any]:
    """Add a board, auto-detecting the ATS type and slug from a pasted URL. Duplicates are reported."""
    url = (url or "").strip()
    detected = detect_board(url) if url else None
    kind = detected[0] if detected else normalise_ats_type(ats_type)
    slug = detected[1] if detected else (board_slug or "").strip()
    if kind and kind not in ATS_TYPES:
        kind = ""
    if kind in PULLABLE_TYPES and not detected and not board_slug:
        kind = ""
    if not kind:
        if url:
            kind = "custom"
        else:
            return {
                "ok": False,
                "status": "invalid",
                "message": "Paste a board URL or give an ATS type and slug.",
            }
    if kind in ("ashby", "greenhouse", "lever"):
        if not slug and url and _SLUG_OK_RE.match(url):
            slug = url
        if not slug or not _SLUG_OK_RE.match(slug):
            return {
                "ok": False,
                "status": "invalid",
                "message": "Could not find an Ashby, Greenhouse or Lever board slug in that URL.",
            }
        stored_url = board_url_for(kind, slug)
    else:
        if not url.lower().startswith(("http://", "https://")):
            return {
                "ok": False,
                "status": "invalid",
                "message": "Custom boards need a full http(s) careers URL.",
            }
        slug = slug or (urlsplit(url).netloc.lower() + urlsplit(url).path.rstrip("/").lower())
        stored_url = url
    name = (company or "").strip() or slug
    existing = _find_existing(conn, kind, slug, stored_url)
    if existing is not None:
        return {
            "ok": True,
            "status": "duplicate",
            "id": int(existing["id"]),
            "message": f"{existing['company']} ({kind}: {existing['board_slug']}) is already in the board list.",
        }
    cur = conn.execute(
        """
        INSERT INTO ats_boards (company, ats_type, board_slug, board_url, enabled, tags, notes, last_status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)
        """,
        (
            name,
            kind,
            slug,
            stored_url,
            1 if enabled else 0,
            (tags or "").strip(),
            (notes or "").strip(),
            utc_now_iso(),
        ),
    )
    return {
        "ok": True,
        "status": "added",
        "id": int(cur.lastrowid or 0),
        "message": f"Added {name} ({kind}: {slug}).",
    }


def set_board_enabled(conn: sqlite3.Connection, board_id: int, enabled: bool | None = None) -> dict[str, Any]:
    board = get_ats_board(conn, board_id)
    if board is None:
        return {"ok": False, "message": "Board not found."}
    new_val = (not board["enabled"]) if enabled is None else bool(enabled)
    conn.execute("UPDATE ats_boards SET enabled = ? WHERE id = ?", (1 if new_val else 0, int(board_id)))
    return {
        "ok": True,
        "enabled": new_val,
        "message": f"{board['company']} {'enabled' if new_val else 'disabled'}.",
    }


def delete_ats_board(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    """Remove a board from the directory only. Job leads already pulled from it are kept."""
    board = get_ats_board(conn, board_id)
    if board is None:
        return {"ok": False, "message": "Board not found."}
    conn.execute("DELETE FROM ats_boards WHERE id = ?", (int(board_id),))
    return {
        "ok": True,
        "message": f"Removed {board['company']} from the board list. Its pulled leads are kept.",
    }


# ==================== CSV IMPORT ====================

_COL_ALIASES: dict[str, tuple[str, ...]] = {
    "company": (
        "company",
        "name",
        "company_name",
        "company name",
        "organisation",
        "organization",
        "employer",
    ),
    "url": (
        "url",
        "board_url",
        "board url",
        "careers_url",
        "careers url",
        "careers",
        "jobs_url",
        "ats_url",
        "link",
        "careers_page",
        "board",
        "job_board_url",
    ),
    "ats": ("ats", "ats_type", "ats type", "provider", "platform", "ats_provider"),
    "slug": ("slug", "board_slug", "token", "board_token"),
    "tags": ("tags", "tag", "tier", "category", "location_fit"),
    "notes": ("notes", "note", "why_fit", "why fit", "reason", "comments"),
}


def _norm_header(h: str) -> str:
    return re.sub(r"\s+", " ", (h or "").replace("\ufeff", "").strip().lower())


def _map_columns(headers: list[str]) -> dict[str, str]:
    norm = {_norm_header(h): h for h in headers if h is not None}
    out: dict[str, str] = {}
    for field, aliases in _COL_ALIASES.items():
        for a in aliases:
            if a in norm:
                out[field] = norm[a]
                break
    return out


def import_ats_boards_csv(conn: sqlite3.Connection, text: str, source_label: str = "csv") -> dict[str, Any]:
    """Import company boards from a CSV directory with flexible column names.

    Ashby, Greenhouse and Lever boards are auto-detected from URLs in any column (or from the
    ATS column plus a slug). Other careers pages (Workday, Workable, SmartRecruiters, direct
    portals) are stored as custom direct links. Rows with no URL at all are skipped.
    """
    raw = (text or "").lstrip("\ufeff")
    if not raw.strip():
        return {
            "ok": False,
            "message": "The CSV is empty.",
            "added": 0,
            "duplicates": 0,
            "skipped": 0,
            "rows": [],
        }
    try:
        dialect: Any = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(raw), dialect=dialect)
    headers = list(reader.fieldnames or [])
    cols = _map_columns(headers)
    added = duplicates = skipped = 0
    rows_out: list[dict[str, Any]] = []
    by_type: dict[str, int] = {}

    for n, row in enumerate(reader, start=2):
        values = {k: (v or "").strip() for k, v in row.items() if isinstance(k, str) and isinstance(v, str)}
        company = values.get(cols.get("company", ""), "")
        url = values.get(cols.get("url", ""), "")
        ats_text = values.get(cols.get("ats", ""), "")
        slug_col = values.get(cols.get("slug", ""), "")
        detected = detect_board(url) if url else None
        if detected is None:
            for v in values.values():
                detected = detect_board(v)
                if detected:
                    break
        kind = slug = ""
        if detected:
            kind, slug = detected
        else:
            ats_kind = normalise_ats_type(ats_text)
            if ats_kind in PULLABLE_TYPES or ats_kind == "lever":
                if slug_col and _SLUG_OK_RE.match(slug_col):
                    kind, slug = ats_kind, slug_col
                elif ats_kind == "greenhouse":
                    m = _GH_PAREN_SLUG_RE.search(ats_text + " " + " ".join(values.values()))
                    if m:
                        kind, slug = "greenhouse", m.group(1)
        direct = False
        if not kind:
            if url.lower().startswith(("http://", "https://")):
                direct = True
            else:
                skipped += 1
                rows_out.append(
                    {
                        "line": n,
                        "company": company,
                        "url": url,
                        "status": "skipped",
                        "reason": f"No Ashby, Greenhouse or Lever board detected ({ats_text or 'unknown ATS'})",
                    }
                )
                continue
        tags = ", ".join(t for t in dict.fromkeys([values.get(cols.get("tags", ""), ""), source_label]) if t)
        notes = values.get(cols.get("notes", ""), "")
        if direct:
            kind = "custom"
            res = add_ats_board(
                conn,
                company=company,
                url=url,
                ats_type="custom",
                tags=tags,
                notes=(f"{ats_text}. {notes}" if ats_text and notes else (ats_text or notes)),
            )
        else:
            res = add_ats_board(conn, company=company, ats_type=kind, board_slug=slug, tags=tags, notes=notes)
        if res["status"] == "added":
            added += 1
            by_type[kind] = by_type.get(kind, 0) + 1
        elif res["status"] == "duplicate":
            duplicates += 1
        else:
            skipped += 1
        rows_out.append(
            {
                "line": n,
                "company": company or slug,
                "url": url if direct else board_url_for(kind, slug),
                "status": res["status"],
                "reason": res["message"] + (" (stored as a direct careers link)" if direct else ""),
            }
        )

    total = added + duplicates + skipped
    return {
        "ok": True,
        "message": f"CSV import: {added} boards added, {duplicates} already listed, {skipped} skipped (no URL) out of {total} rows.",
        "columns": cols,
        "added": added,
        "added_by_type": by_type,
        "duplicates": duplicates,
        "skipped": skipped,
        "rows": rows_out,
    }


# ==================== PULLING ====================


def _parse_ashby(payload: Any, board: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
    for it in jobs if isinstance(jobs, list) else []:
        if not isinstance(it, dict) or it.get("isListed") is False:
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        locs = [str(it.get("location") or "").strip()]
        for sec in it.get("secondaryLocations") or []:
            if isinstance(sec, dict) and sec.get("location"):
                locs.append(str(sec["location"]).strip())
        addr = it.get("address")
        if isinstance(addr, dict) and isinstance(addr.get("postalAddress"), dict):
            country = str(addr["postalAddress"].get("addressCountry") or "").strip()
            if country:
                locs.append(country)
        remote = it.get("isRemote") is True or str(it.get("workplaceType") or "").lower() == "remote"
        desc = str(it.get("descriptionPlain") or "") or html_to_plain_text(
            str(it.get("descriptionHtml") or "")
        )
        out.append(
            {
                "title": title,
                "locations": [p for p in locs if p],
                "remote": remote,
                "url": str(it.get("jobUrl") or it.get("applyUrl") or ""),
                "department": " / ".join(
                    p for p in (str(it.get("department") or ""), str(it.get("team") or "")) if p
                ),
                "employment_type": str(it.get("employmentType") or ""),
                "posted": parse_flexible_date(str(it.get("publishedAt") or "")).iso,
                "description": desc,
            }
        )
    return out


def _parse_greenhouse(payload: Any, board: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
    for it in jobs if isinstance(jobs, list) else []:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        loc_obj = it.get("location")
        loc = (
            str(loc_obj.get("name") or "").strip()
            if isinstance(loc_obj, dict)
            else str(loc_obj or "").strip()
        )
        offices = [str(o.get("name") or "") for o in (it.get("offices") or []) if isinstance(o, dict)]
        deps = [str(d.get("name") or "") for d in (it.get("departments") or []) if isinstance(d, dict)]
        locs = [loc] + [o for o in offices if o and o != loc]
        out.append(
            {
                "title": title,
                "locations": [p for p in locs if p],
                "remote": bool(_REMOTE_RE.search(" ".join(locs))),
                "url": str(it.get("absolute_url") or ""),
                "department": " / ".join(d for d in deps if d),
                "employment_type": "",
                "posted": parse_flexible_date(
                    str(it.get("first_published") or it.get("updated_at") or "")
                ).iso,
                "description": html_to_plain_text(str(it.get("content") or "")),
            }
        )
    return out


def _parse_lever(payload: Any, board: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    items = (
        payload
        if isinstance(payload, list)
        else (payload.get("data", []) if isinstance(payload, dict) else [])
    )
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        title = str(it.get("text") or "").strip()
        if not title:
            continue
        cats_raw = it.get("categories")
        cats: dict[str, Any] = cats_raw if isinstance(cats_raw, dict) else {}
        locs = [str(cats.get("location") or "").strip()]
        for extra in cats.get("allLocations") or []:
            if isinstance(extra, str) and extra.strip():
                locs.append(extra.strip())
        country = str(it.get("country") or "").strip()
        if country:
            locs.append("United Kingdom" if country.upper() == "GB" else country)
        workplace = str(it.get("workplaceType") or "").strip().lower()
        posted = None
        created = it.get("createdAt")
        if isinstance(created, (int, float)) and created > 0:
            posted = datetime.fromtimestamp(created / 1000.0, tz=UTC).date().isoformat()
        dept = " / ".join(str(cats.get(k) or "").strip() for k in ("department", "team") if cats.get(k))
        out.append(
            {
                "title": title,
                "locations": list(dict.fromkeys(p for p in locs if p)),
                "remote": workplace == "remote",
                "url": str(it.get("hostedUrl") or it.get("applyUrl") or ""),
                "department": dept,
                "employment_type": str(cats.get("commitment") or ""),
                "posted": posted,
                "description": str(it.get("descriptionPlain") or ""),
            }
        )
    return out


def location_ok(locations: list[str], remote: bool, scope: str = DEFAULT_LOCATION_SCOPE) -> bool:
    """Keep roles that suit the location scope (default UK, Wales, EMEA, Europe, worldwide and remote)."""
    return location_in_scope(locations, remote, scope)


def keyword_ok(posting: dict[str, Any], pattern: re.Pattern[str]) -> bool:
    return bool(pattern.search(str(posting.get("title") or "")))


def watchlist_title_excluded(title: str, settings: Settings | None = None) -> bool:
    """Apply the watchlist title exclude list used by the 10 collector boards."""
    cfg = load_watchlist(settings).get("title_prefilter", {}) or {}
    if not cfg.get("enabled", True):
        return False
    low = f" {(title or '').lower()} "
    for raw in cfg.get("exclude_keywords", []) or []:
        ex = str(raw).lower()
        if ex and ex in low:
            return True
    return False


def fetch_board(board: dict[str, Any], client: httpx.Client) -> tuple[list[dict[str, Any]], str]:
    ats_type = str(board["ats_type"])
    slug = str(board["board_slug"])
    if ats_type == "ashby":
        resp = client.get(ASHBY_API.format(slug=slug))
    elif ats_type == "greenhouse":
        resp = client.get(GREENHOUSE_API.format(slug=slug), params={"content": "true"})
    elif ats_type == "lever":
        resp = client.get(LEVER_API.format(slug=slug), params={"mode": "json"})
    else:
        raise ValueError("Direct careers links have no public API to pull.")
    resp.raise_for_status()
    payload = resp.json()
    if ats_type == "ashby":
        postings = _parse_ashby(payload, board)
    elif ats_type == "greenhouse":
        postings = _parse_greenhouse(payload, board)
    else:
        postings = _parse_lever(payload, board)
    return postings, "OK"


def _record(conn: sqlite3.Connection, board_id: int, status: str) -> None:
    conn.execute(
        "UPDATE ats_boards SET last_pulled_at = ?, last_status = ? WHERE id = ?",
        (utc_now_iso(), status[:300], int(board_id)),
    )


def pull_ats_boards(
    conn: sqlite3.Connection,
    board_ids: list[int] | None = None,
    keyword_filter: bool = True,
    location_filter: bool = True,
    keywords: list[str] | None = None,
    client: httpx.Client | None = None,
    settings: Settings | None = None,
    breadth: str | None = None,
    location_scope: str | None = None,
) -> dict[str, Any]:
    """Pull one board or all enabled boards, filter, dedupe, score and add new leads to the shortlist.

    breadth is focused (IAM and security keywords), broad (all IT, cloud, security, data and tech)
    or wide_open (no keyword filter). keyword_filter=False also means wide open.
    """
    s = settings or get_settings()
    # Direct callers that pass nothing keep the original focused keywords; the UI and API pass broad.
    breadth = "wide_open" if not keyword_filter else normalise_breadth(breadth, default="focused")
    if breadth == "wide_open":
        keyword_filter = False
    scope = "anywhere" if not location_filter else normalise_location_scope(location_scope)
    if board_ids:
        boards = [b for b in (get_ats_board(conn, i) for i in board_ids) if b is not None]
    else:
        boards = [b for b in list_ats_boards(conn) if b["enabled"]]
    pattern = keyword_pattern(keywords, breadth)
    conn.commit()
    own = client is None
    http = client or httpx.Client(timeout=20.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
    results: list[dict[str, Any]] = []
    totals = {"fetched": 0, "matched": 0, "inserted": 0, "duplicates": 0, "invalid": 0}

    def _blank_entry(b: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": b["id"],
            "company": b["company"],
            "ats_type": b["ats_type"],
            "board_slug": b["board_slug"],
            "ok": False,
            "fetched": 0,
            "matched": 0,
            "inserted": 0,
            "duplicates": 0,
            "invalid": 0,
            "message": "",
            "leads": [],
        }

    fetched_by_id: dict[int, tuple[list[dict[str, Any]] | None, str]] = {}
    pullable = [b for b in boards if b["ats_type"] in PULLABLE_TYPES]
    try:
        if pullable:
            workers = min(8, len(pullable))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(fetch_board, b, http): b for b in pullable}
                for fut in as_completed(future_map):
                    board = future_map[fut]
                    try:
                        postings, _ = fut.result()
                        fetched_by_id[int(board["id"])] = (postings, "")
                    except httpx.HTTPStatusError as exc:
                        fetched_by_id[int(board["id"])] = (None, f"HTTP {exc.response.status_code}")
                    except Exception as exc:
                        fetched_by_id[int(board["id"])] = (None, f"{type(exc).__name__}: {str(exc)[:140]}")

        for b in boards:
            entry = _blank_entry(b)
            if b["ats_type"] not in PULLABLE_TYPES:
                entry["skipped"] = True
                entry["message"] = (
                    "Skipped: direct careers link with no public API. Open the link to browse roles."
                )
                results.append(entry)
                continue
            postings, err = fetched_by_id.get(int(b["id"]), (None, "Board was not fetched"))
            if err or postings is None:
                entry["message"] = err or "Board was not fetched"
                _record(conn, int(b["id"]), entry["message"])
                conn.commit()
                results.append(entry)
                continue

            kept: list[LeadIn] = []
            filtered_loc = filtered_kw = filtered_ex = 0
            for p in postings:
                if watchlist_title_excluded(str(p.get("title") or ""), s):
                    filtered_ex += 1
                    continue
                if location_filter and not location_ok(p["locations"], bool(p["remote"]), scope):
                    filtered_loc += 1
                    continue
                if keyword_filter and not keyword_ok(p, pattern):
                    filtered_kw += 1
                    continue
                loc_text = "; ".join(dict.fromkeys(p["locations"]))
                if p["remote"] and not _REMOTE_RE.search(loc_text):
                    loc_text = f"{loc_text} (Remote)" if loc_text else "Remote"
                note_bits = [x for x in (p["department"], p["employment_type"]) if x]
                kept.append(
                    LeadIn(
                        title=p["title"],
                        company=str(b["company"]),
                        location=loc_text,
                        url=p["url"],
                        source=source_for_board(str(b["ats_type"]), str(b["board_slug"])),
                        notes="; ".join(note_bits),
                        description=p["description"] or "; ".join(note_bits),
                        posted_date=p["posted"],
                    )
                )
            src = source_for_board(str(b["ats_type"]), str(b["board_slug"]))
            res = ingest_leads(conn, kept, source=src, channel="ats_board", settings=s)
            ids = [
                int(r["job_id"]) for r in res["results"] if r.get("status") == "inserted" and r.get("job_id")
            ]
            if ids:
                marks = ",".join("?" for _ in ids)
                conn.execute(f"UPDATE jobs SET source = ? WHERE id IN ({marks})", [src, *ids])
            entry.update(
                ok=True,
                fetched=len(postings),
                matched=len(kept),
                inserted=int(res["inserted"]),
                duplicates=int(res["duplicates"]),
                invalid=int(res["invalid"]),
                leads=res["results"][:100],
            )
            entry["message"] = (
                f"OK: {len(postings)} roles, {len(kept)} matched, {res['inserted']} added, "
                f"{res['duplicates']} duplicates"
                + (
                    f" ({filtered_loc} outside location filter, {filtered_kw} outside keyword filter, {filtered_ex} watchlist title excludes)"
                    if (filtered_loc or filtered_kw or filtered_ex)
                    else ""
                )
            )
            _record(conn, int(b["id"]), entry["message"])
            conn.commit()
            for k in totals:
                totals[k] += int(entry[k])
            results.append(entry)
    finally:
        if own:
            http.close()

    pulled = [r for r in results if r["ok"]]
    skipped_links = [r for r in results if r.get("skipped")]
    failed = [r for r in results if not r["ok"] and not r.get("skipped")]
    return {
        "ok": bool(pulled) or not results,
        "boards": results,
        "boards_pulled": len(pulled),
        "boards_failed": len(failed),
        "boards_skipped_direct_links": len(skipped_links),
        "keyword_filter": keyword_filter,
        "breadth": breadth,
        "location_filter": location_filter,
        "location_scope": scope,
        **totals,
        "message": (
            f"Pulled {len(pulled)} board(s), {len(failed)} failed, "
            f"{len(skipped_links)} direct links skipped: {totals['fetched']} roles seen, "
            f"{totals['matched']} matched filters, {totals['inserted']} new leads added, {totals['duplicates']} duplicates skipped."
        ),
    }


__all__ = [
    "normalise_location_scope",
    "LOCATION_SCOPE_CHOICES",
    "DEFAULT_LOCATION_SCOPE",
    "BREADTH_CHOICES",
    "BROAD_KEYWORDS",
    "DEFAULT_KEYWORDS",
    "LOCATION_SCOPES",
    "SEEDED_BOARDS",
    "add_ats_board",
    "delete_ats_board",
    "detect_board",
    "import_ats_boards_csv",
    "keyword_ok",
    "list_ats_boards",
    "location_ok",
    "normalise_breadth",
    "pull_ats_boards",
    "seed_ats_boards",
    "set_board_enabled",
]


def seed_directory_boards(conn: sqlite3.Connection, csv_path: Path | None = None) -> dict[str, Any]:
    """Import the bundled company careers directory CSV (idempotent, keeps user edits)."""
    path = csv_path or (get_settings().seed_dir / DIRECTORY_SEED_FILE)
    if not path.exists():
        return {"ok": False, "message": f"Directory CSV not found at {path}", "added": 0}
    return import_ats_boards_csv(conn, path.read_text(encoding="utf-8-sig"), source_label="careers-directory")
