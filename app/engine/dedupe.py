"""Deduplication engine comparing collected jobs against applications, shortlist, not-applying, and earlier jobs."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from rapidfuzz import fuzz

from app.engine.normalize import employers_match, normalise_company, normalise_location, normalise_title
from app.engine.resolver import canonicalise_url, extract_ats_job_key


@dataclass(frozen=True)
class DedupeMatch:
    status: (
        str  # new | duplicate_applied | duplicate_shortlist | duplicate_not_applying | duplicate_collected
    )
    match_type: str  # "" | exact_url | ats_key | reference | fuzzy_same_company
    match_id: int | None
    match_label: str
    similarity: float


def _extract_reference_tokens(text: str) -> set[str]:
    if not text:
        return set()
    # Match structured job references like R0001234, REF303448G, 4997701101, RES01654
    tokens = set()
    for m in re.finditer(r"\b(?:[A-Za-z]{1,4}\d{4,}[A-Za-z]?|\d{6,})\b", text):
        tok = m.group(0).lower()
        if not tok.startswith(("2025", "2026", "2027")):
            tokens.add(tok)
    return tokens


SENIORITY_TOKENS = (
    "senior",
    "staff",
    "principal",
    "lead",
    "junior",
    "graduate",
    "intern",
    "trainee",
    "apprentice",
    "associate",
    "director",
    "head",
    "vp",
    "chief",
    "manager",
)

KNOWN_CITIES = (
    "cardiff",
    "riverdale",
    "bristol",
    "london",
    "manchester",
    "birmingham",
    "swansea",
    "newport",
    "pontypridd",
    "pencoed",
    "talbot green",
    "leeds",
    "edinburgh",
    "glasgow",
    "belfast",
    "reading",
    "worcester",
    "bath",
    "cambridge",
    "oxford",
    "exeter",
    "sheffield",
    "liverpool",
    "newcastle",
    "nottingham",
    "milton keynes",
    "southampton",
    "brighton",
    "coventry",
    "leicester",
    "derby",
    "denham",
    "glenrothes",
    "wakefield",
    "york",
    "new york",
    "barcelona",
    "copenhagen",
    "dublin",
    "berlin",
    "paris",
    "amsterdam",
    "serbia",
    "belgrade",
)


def _extract_seniority_and_levels(title_raw: str) -> set[str]:
    """Extract meaningful seniority tokens and level numerals (I, II, III, 1, 2, 3) from a job title."""
    if not title_raw:
        return set()
    s = title_raw.lower().replace("\u00a0", " ").replace("\u202f", " ")
    s = s.replace("\u2014", " ").replace("\u2013", " ")
    # Expand snr/jnr
    s = re.sub(r"\bsnr\b", "senior", s)
    s = re.sub(r"\bjnr\b", "junior", s)
    # Remove duration/ordinal noise so '12 month FTC', '2nd line', '1st line' do not act as level numerals
    s = re.sub(r"\b\d+\s*[- ]?(?:month|months|mth|mths|week|weeks|day|days|year|years)\b", " ", s)
    s = re.sub(r"\b\d+(?:st|nd|rd|th)\b", " ", s)

    tokens: set[str] = set()
    for tok in SENIORITY_TOKENS:
        if re.search(rf"\b{re.escape(tok)}\b", s):
            tokens.add(tok)
    for m in re.finditer(r"\b(i|ii|iii|iv|v|[1-5])\b", s):
        tokens.add(f"lvl:{m.group(1)}")
    return tokens


def _extract_cities(loc: str) -> set[str]:
    norm = normalise_location(loc)
    if not norm:
        return set()
    found: set[str] = set()
    for city in KNOWN_CITIES:
        if city == "york" and re.search(r"\bnew\s+york\b", norm):
            continue
        if re.search(rf"\b{re.escape(city)}\b", norm):
            found.add(city)
    return found


def _locations_conflict(loc_a: str, loc_b: str) -> bool:
    """Return True if two locations specify different cities and neither is remote."""
    a = normalise_location(loc_a)
    b = normalise_location(loc_b)
    if not a or not b:
        return False
    if "remote" in a or "remote" in b:
        return False
    cities_a = _extract_cities(a)
    cities_b = _extract_cities(b)
    return bool(cities_a and cities_b and not (cities_a & cities_b))


def _location_overlap(loc_a: str, loc_b: str) -> bool:
    if not loc_a or not loc_b:
        return False
    if _locations_conflict(loc_a, loc_b):
        return False
    a = normalise_location(loc_a)
    b = normalise_location(loc_b)
    if a == b:
        return True
    if "remote" in a and "remote" in b:
        return True
    cities_a = _extract_cities(a)
    cities_b = _extract_cities(b)
    if cities_a and cities_b and (cities_a & cities_b):
        return True
    return fuzz.token_set_ratio(a, b) >= 80


def _compare_pair(
    job_title_norm: str,
    job_title_raw: str,
    job_company_norm: str,
    job_company_raw: str,
    job_location_norm: str,
    job_canon_url: str,
    job_ats_key: str | None,
    job_refs: set[str],
    cand_title_norm: str,
    cand_title_raw: str,
    cand_company_norm: str,
    cand_company_raw: str,
    cand_location_norm: str,
    cand_canon_url: str,
    cand_refs: set[str],
) -> tuple[str, float] | None:
    """Return (match_type, similarity) if pair is a duplicate, else None."""
    # 1. Exact canonical URL
    if job_canon_url and cand_canon_url and job_canon_url == cand_canon_url:
        return ("exact_url", 100.0)

    # 2. Exact ATS job key
    cand_ats_key = extract_ats_job_key(cand_canon_url) if cand_canon_url else None
    if job_ats_key and cand_ats_key and job_ats_key == cand_ats_key:
        return ("ats_key", 100.0)

    # 3. Reference number exact match, still requiring the same employer
    shared_refs = job_refs & cand_refs
    same_employer = employers_match(job_company_raw, cand_company_raw)
    if shared_refs and same_employer:
        max_len = max(len(r) for r in shared_refs)
        title_sim_ref = (
            fuzz.token_set_ratio(job_title_norm, cand_title_norm)
            if (job_title_norm and cand_title_norm)
            else 0
        )
        if max_len >= 7 or title_sim_ref >= 60:
            return ("reference", 98.0)

    if not job_title_norm or not cand_title_norm:
        return None

    # Seniority tokens and level numerals are meaningful: do not merge when they differ
    job_levels = _extract_seniority_and_levels(job_title_raw)
    cand_levels = _extract_seniority_and_levels(cand_title_raw)
    if job_levels != cand_levels:
        return None

    # Do not merge different non-remote locations (e.g. London vs Leeds)
    if _locations_conflict(job_location_norm, cand_location_norm):
        return None

    t_set = float(fuzz.token_set_ratio(job_title_norm, cand_title_norm))
    t_sort = float(fuzz.token_sort_ratio(job_title_norm, cand_title_norm))
    # Blend token_set and token_sort so short subsets like "business analyst"
    # do not match unrelated longer titles like "credit analyst business borrowing".
    title_sim = 0.45 * t_set + 0.55 * t_sort
    if title_sim < 68.0 or t_sort < 55.0:
        return None

    if not same_employer:
        return None

    comp_sim = (
        float(fuzz.token_set_ratio(job_company_norm, cand_company_norm))
        if (job_company_norm and cand_company_norm)
        else 100.0
    )
    loc_match = _location_overlap(job_location_norm, cand_location_norm)

    # 4. Same company (catches exact and renamed roles at the same employer)
    if title_sim >= 82.0 and t_sort >= 68.0:
        combined = round(0.6 * title_sim + 0.4 * max(comp_sim, 82.0), 1)
        return ("fuzzy_same_company", combined)
    if title_sim >= 72.0 and t_sort >= 60.0 and loc_match:
        combined = round(0.55 * title_sim + 0.35 * max(comp_sim, 82.0) + 10.0, 1)
        return ("fuzzy_same_company", min(99.0, combined))

    return None


def find_duplicate_for_job(
    conn: sqlite3.Connection,
    job_id: int | None,
    title: str,
    company: str,
    location: str,
    url: str,
    source_job_id: str = "",
    source: str = "",
) -> DedupeMatch:
    """Compare a single job against applications, shortlist, not-applying, and earlier collected jobs."""
    job_title_norm = normalise_title(title)
    job_company_norm = normalise_company(company)
    job_location_norm = normalise_location(location)
    job_canon_url = canonicalise_url(url)
    job_ats_key = extract_ats_job_key(job_canon_url)
    job_refs = _extract_reference_tokens(f"{source_job_id} {title} {url}")

    # Priority 1: Applications (already applied)
    best: DedupeMatch | None = None
    for row in conn.execute(
        """
        SELECT id, hunt_number, role, role_norm, employer, employer_norm,
               location_work_pattern, location_norm, reference, canonical_url, status_raw
        FROM applications
        """
    ).fetchall():
        cand_refs = _extract_reference_tokens(f"{row['reference']} {row['role']} {row['canonical_url']}")
        hit = _compare_pair(
            job_title_norm,
            title,
            job_company_norm,
            company,
            job_location_norm,
            job_canon_url,
            job_ats_key,
            job_refs,
            row["role_norm"] or normalise_title(row["role"]),
            row["role"],
            row["employer_norm"] or normalise_company(row["employer"]),
            row["employer"],
            row["location_norm"] or normalise_location(row["location_work_pattern"]),
            row["canonical_url"] or "",
            cand_refs,
        )
        if hit and (best is None or hit[1] > best.similarity):
            num = f"#{row['hunt_number']} " if row["hunt_number"] else ""
            label = f"Applied {num}{row['employer']} - {row['role']} ({row['status_raw']})"
            best = DedupeMatch("duplicate_applied", hit[0], int(row["id"]), label, hit[1])
            if hit[1] >= 99.0:
                return best
    if best is not None:
        return best

    # Priority 2 & 3: Tracker items (Shortlist and Not Applying)
    for list_type, status_name in (
        ("shortlist", "duplicate_shortlist"),
        ("not_applying", "duplicate_not_applying"),
    ):
        for row in conn.execute(
            """
            SELECT id, hunt_number, role, role_norm, employer, employer_norm,
                   location_work_pattern, location_norm, canonical_url, status_raw
            FROM tracker_items
            WHERE list_type = ?
            """,
            (list_type,),
        ).fetchall():
            cand_refs = _extract_reference_tokens(f"{row['role']} {row['canonical_url']}")
            hit = _compare_pair(
                job_title_norm,
                title,
                job_company_norm,
                company,
                job_location_norm,
                job_canon_url,
                job_ats_key,
                job_refs,
                row["role_norm"] or normalise_title(row["role"]),
                row["role"],
                row["employer_norm"] or normalise_company(row["employer"]),
                row["employer"],
                row["location_norm"] or normalise_location(row["location_work_pattern"]),
                row["canonical_url"] or "",
                cand_refs,
            )
            if hit and (best is None or hit[1] > best.similarity):
                num = f"#{row['hunt_number']} " if row["hunt_number"] else ""
                prefix = "Shortlist" if list_type == "shortlist" else "Not Applying"
                label = f"{prefix} {num}{row['employer']} - {row['role']}"
                best = DedupeMatch(status_name, hit[0], int(row["id"]), label, hit[1])
                if hit[1] >= 99.0:
                    return best
        if best is not None:
            return best

    # Priority 4: Earlier collected jobs (with lower id)
    query = """
        SELECT id, source, source_job_id, title, title_norm, company, company_norm,
               location, location_norm, canonical_url, resolved_url
        FROM jobs
        WHERE (? IS NULL OR id < ?)
    """
    for row in conn.execute(query, (job_id, job_id)).fetchall():
        # Distinct openings on the exact same ATS board with different job IDs are only duplicates if titles are near-identical
        same_ats_board = bool(source and row["source"] == source and source_job_id != row["source_job_id"])
        cand_url = row["resolved_url"] or row["canonical_url"] or ""
        cand_refs = _extract_reference_tokens(f"{row['source_job_id']} {row['title']} {cand_url}")
        hit = _compare_pair(
            job_title_norm,
            title,
            job_company_norm,
            company,
            job_location_norm,
            job_canon_url,
            job_ats_key,
            job_refs,
            row["title_norm"] or normalise_title(row["title"]),
            row["title"],
            row["company_norm"] or normalise_company(row["company"]),
            row["company"],
            row["location_norm"] or normalise_location(row["location"]),
            cand_url,
            cand_refs,
        )
        if hit and same_ats_board and hit[1] < 95.0:
            continue
        if hit and (best is None or hit[1] > best.similarity):
            label = f"Collected ({row['source']}) {row['company']} - {row['title']}"
            best = DedupeMatch("duplicate_collected", hit[0], int(row["id"]), label, hit[1])
            if hit[1] >= 99.0:
                return best

    if best is not None:
        return best
    return DedupeMatch("new", "", None, "", 0.0)


def dedupe_all_jobs(conn: sqlite3.Connection) -> dict[str, int]:
    """Run deduplication across all collected jobs (respecting manual overrides)."""
    rows = conn.execute(
        """
        SELECT id, source, source_job_id, title, company, location, url, canonical_url, resolved_url, dedupe_override
        FROM jobs
        ORDER BY id ASC
        """
    ).fetchall()

    counts: dict[str, int] = {
        "new": 0,
        "duplicate_applied": 0,
        "duplicate_shortlist": 0,
        "duplicate_not_applying": 0,
        "duplicate_collected": 0,
        "overridden": 0,
    }

    for row in rows:
        if row["dedupe_override"]:
            counts["overridden"] += 1
            continue
        match = find_duplicate_for_job(
            conn=conn,
            job_id=int(row["id"]),
            title=row["title"],
            company=row["company"],
            location=row["location"],
            url=row["resolved_url"] or row["canonical_url"] or row["url"],
            source_job_id=row["source_job_id"],
            source=row["source"],
        )
        conn.execute(
            """
            UPDATE jobs
            SET dedupe_status = ?,
                dedupe_match_type = ?,
                dedupe_match_id = ?,
                dedupe_match_label = ?,
                dedupe_similarity = ?
            WHERE id = ?
            """,
            (
                match.status,
                match.match_type,
                match.match_id,
                match.match_label,
                match.similarity,
                row["id"],
            ),
        )
        counts[match.status] = counts.get(match.status, 0) + 1
        # Release the write lock often so page saves and kanban moves can proceed.
        if sum(counts.values()) % 20 == 0:
            conn.commit()

    conn.commit()
    return counts
