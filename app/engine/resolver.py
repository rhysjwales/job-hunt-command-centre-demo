"""URL canonicalisation, ATS identifier extraction, and bounded GET/HEAD redirect resolution."""

from __future__ import annotations

import re
import sqlite3
import time
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx

from app.config import USER_AGENT

AGGREGATOR_REDIRECT_HOSTS = (
    "adzuna.co.uk",
    "adzuna.com",
    "www.adzuna.co.uk",
    "www.adzuna.com",
    "reed.co.uk",
    "www.reed.co.uk",
    "indeed.com",
    "uk.indeed.com",
    "indeedemail.com",
    "lnkd.in",
    "totaljobs.com",
    "www.totaljobs.com",
    "bit.ly",
    "t.co",
    "awstrack.me",
)

REDIRECT_PARAM_KEYS = (
    "url",
    "u",
    "target",
    "dest",
    "destination",
    "redirect",
    "redirect_url",
    "redirect_uri",
    "goto",
    "next",
    "adurl",
    "joburl",
    "link",
)

TRACKING_PARAM_PREFIXES = (
    "utm_",
    "mc_",
    "hsa_",
    "campaign",
    "tracking",
    "trk",
    "gh_",
    "lever-",
    "ashby_",
    "icid",
    "elq",
)

TRACKING_PARAM_EXACT = {
    "fbclid",
    "gclid",
    "msclkid",
    "ref",
    "referrer",
    "source",
    "src",
    "s",
    "si",
    "igshid",
    "jk_src",
    "from",
    "via",
    "partner",
    "affiliate",
    "clickid",
    "actionkey",
    "eid",
    "midtoken",
    "lipi",
    "licu",
}


def unwrap_redirect_url(url: str) -> str:
    """Unwrap aggregator redirect wrappers that carry the destination URL in a query parameter."""
    if not url:
        return ""
    current = url.strip()
    for _ in range(3):
        parsed = urlparse(current)
        if not parsed.query:
            break
        params = parse_qsl(parsed.query, keep_blank_values=False)
        found_nested = ""
        for k, v in params:
            if k.lower() in REDIRECT_PARAM_KEYS:
                candidate = unquote(v).strip()
                if candidate.startswith(("http://", "https://")):
                    found_nested = candidate
                    break
        if found_nested and found_nested != current:
            current = found_nested
        else:
            break
    return current


def canonicalise_url(url: str) -> str:
    """Canonicalise a URL: unwrap redirect wrappers, lowercase host, drop tracking params and trailing slash."""
    if not url or not url.strip():
        return ""
    raw = unwrap_redirect_url(url.strip())
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]

    path = re.sub(r"//+", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    # Filter tracking query parameters
    kept_params: list[tuple[str, str]] = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl in TRACKING_PARAM_EXACT:
            continue
        if any(kl.startswith(p) for p in TRACKING_PARAM_PREFIXES):
            continue
        kept_params.append((k, v))
    kept_params.sort(key=lambda kv: (kv[0].lower(), kv[1]))
    query = urlencode(kept_params)

    return urlunparse((scheme, netloc, path, "", query, ""))


def extract_ats_job_key(url: str) -> str | None:
    """Extract a stable ATS job identifier from a canonicalised URL when recognisable."""
    if not url:
        return None
    canon = canonicalise_url(url)
    parsed = urlparse(canon)
    host = parsed.netloc.lower()
    path = parsed.path

    # Greenhouse: boards.greenhouse.io/{board}/jobs/{id} or job-boards.greenhouse.io/{board}/jobs/{id}
    m = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", f"{host}{path}")
    if m:
        return f"greenhouse:{m.group(1).lower()}:{m.group(2)}"

    # Lever: jobs.lever.co/{site}/{uuid}
    m = re.search(r"jobs\.lever\.co/([^/]+)/([0-9a-f-]{20,})", f"{host}{path}")
    if m:
        return f"lever:{m.group(1).lower()}:{m.group(2).lower()}"

    # Ashby: jobs.ashbyhq.com/{org}/{uuid}
    m = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([0-9a-f-]{20,})", f"{host}{path}")
    if m:
        return f"ashby:{m.group(1).lower()}:{m.group(2).lower()}"

    # SmartRecruiters: jobs.smartrecruiters.com/{company}/{id}-slug
    m = re.search(r"jobs\.smartrecruiters\.com/([^/]+)/(\d+)", f"{host}{path}")
    if m:
        return f"smartrecruiters:{m.group(1).lower()}:{m.group(2)}"

    # Reed: reed.co.uk/jobs/.../57517288
    m = re.search(r"reed\.co\.uk/jobs/.*/(\d{6,})", f"{host}{path}")
    if m:
        return f"reed:{m.group(1)}"

    # LinkedIn: linkedin.com/jobs/view/4494875496
    m = re.search(r"linkedin\.com/jobs/view/(\d{6,})", f"{host}{path}")
    if m:
        return f"linkedin:{m.group(1)}"

    # Workday: tenant.wd3.myworkdayjobs.com/..._R0001234
    if "myworkdayjobs.com" in host:
        m_wd = re.search(r"([A-Za-z0-9-]+)\.wd\d+\.myworkdayjobs\.com", host)
        m_ref = re.search(r"_([A-Za-z0-9-]{4,})(?:/apply)?$", path)
        if m_wd and m_ref:
            return f"workday:{m_wd.group(1).lower()}:{m_ref.group(1).lower()}"

    return None


def resolve_url(
    url: str,
    client: httpx.Client | None = None,
    max_hops: int = 6,
    timeout: float = 10.0,
) -> str:
    """Follow redirects (HEAD then GET fallback, bounded) to resolve aggregator links to direct URLs."""
    if not url or not url.startswith(("http://", "https://")):
        return canonicalise_url(url)

    current = unwrap_redirect_url(url.strip())
    own_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    try:
        for _ in range(max_hops):
            try:
                resp = http.head(current)
                if resp.status_code in (405, 403, 400):
                    resp = http.get(current)
            except httpx.HTTPError:
                break

            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    break
                nxt = unwrap_redirect_url(urljoin(current, loc))
                if nxt == current:
                    break
                current = nxt
                continue
            break
    finally:
        if own_client:
            http.close()

    return canonicalise_url(current)


def needs_url_resolution(url: str) -> bool:
    """Return True if a URL looks like an aggregator, email-alert, or redirect wrapper URL."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = (parsed.path or "").lower()
    if any(host == h or host.endswith("." + h) for h in AGGREGATOR_REDIRECT_HOSTS):
        return True
    if "linkedin.com" in host and "/comm/" in path:
        return True
    if any(seg in path for seg in ("/land/ad", "/rc/clk", "/pagead/clk", "/redirect", "/click", "/trk/")):
        return True
    if parsed.query:
        for k, _ in parse_qsl(parsed.query, keep_blank_values=False):
            if k.lower() in REDIRECT_PARAM_KEYS:
                return True
    return False


def resolve_pending_job_urls(
    conn: sqlite3.Connection,
    limit: int = 50,
    delay_seconds: float = 0.2,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Resolve aggregator/redirect URLs stored on jobs and persist resolved_url and canonical_url."""
    rows = conn.execute(
        """
        SELECT id, source, url, canonical_url, resolved_url
        FROM jobs
        WHERE resolved_url = '' OR resolved_url IS NULL
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    stats = {"checked": 0, "resolved": 0, "skipped_direct": 0}
    own_client = client is None
    http = client or httpx.Client(
        timeout=10.0,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    try:
        hop_count = 0
        for row in rows:
            raw_url = str(row["url"] or "")
            src = str(row["source"] or "")
            is_agg = needs_url_resolution(raw_url) or src.startswith(("adzuna", "reed", "email_alert:"))
            if not is_agg:
                canon = canonicalise_url(raw_url)
                conn.execute(
                    "UPDATE jobs SET resolved_url = ?, canonical_url = ? WHERE id = ?",
                    (canon, canon, row["id"]),
                )
                stats["skipped_direct"] += 1
                conn.commit()
                continue

            conn.commit()
            if hop_count > 0 and delay_seconds > 0:
                time.sleep(delay_seconds)
            hop_count += 1
            stats["checked"] += 1
            resolved = resolve_url(raw_url, client=http)
            canon = canonicalise_url(resolved or raw_url)
            conn.execute(
                "UPDATE jobs SET resolved_url = ?, canonical_url = ? WHERE id = ?",
                (resolved or canon, canon, row["id"]),
            )
            conn.commit()
            if resolved and resolved != canonicalise_url(raw_url):
                stats["resolved"] += 1
    finally:
        if own_client:
            http.close()

    return stats
