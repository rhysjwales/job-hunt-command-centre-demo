"""Quick Broad Search and Board Launcher for the Job Search hub.

Breadth modes, broad preset chips, location choices and a broad board URL builder covering the
core UK job boards plus direct ATS X-Ray Google searches (Ashby, Greenhouse, Lever, Workable).
The same rules are mirrored in vanilla JS on /search so every link updates live as Alex types.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, quote_plus

DEFAULT_SALARY_FLOOR = 30000
DEFAULT_BREADTH = "broad"

BREADTH_MODES: tuple[dict[str, str], ...] = (
    {
        "id": "focused",
        "label": "Focused (IAM & Governance)",
        "keywords": 'IAM OR "identity and access management" OR "Entra ID" OR SailPoint OR "AI governance" OR "cyber security governance"',
        "hint": "Core IAM, Entra ID, SailPoint, AI and cyber governance roles.",
    },
    {
        "id": "broad",
        "label": "Broad (Adjacent IT, Security, Cloud & Ops)",
        "keywords": 'IT OR "IT systems" OR "cyber security" OR cloud OR M365 OR governance OR GRC OR infrastructure OR platform OR automation OR identity',
        "hint": "Wide OR keywords across IT systems, cyber security, cloud and M365, GRC, infrastructure, platform, automation and identity.",
    },
    {
        "id": "wide_open",
        "label": "Wide Open (Any Role / Custom)",
        "keywords": "",
        "hint": "No keyword or salary limits. Type one broad term such as IT, security, analyst or engineer, or leave it blank.",
    },
)

LOCATIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "south_wales_bristol",
        "label": "South Wales & Bristol (Riverdale / Cardiff / Bristol)",
        "location": "Cardiff",
        "remote": False,
        "xray": '("South Wales" OR Cardiff OR Riverdale OR Bristol)',
    },
    {
        "id": "south_wales",
        "label": "South Wales (Riverdale / Cardiff / Swansea / Newport)",
        "location": "Cardiff",
        "remote": False,
        "xray": '("South Wales" OR Cardiff OR Riverdale OR Swansea OR Newport OR Wales)',
    },
    {
        "id": "bristol_bath",
        "label": "Bristol & Bath",
        "location": "Bristol",
        "remote": False,
        "xray": "(Bristol OR Bath)",
    },
    {"id": "uk_remote", "label": "Remote UK", "location": "Remote", "remote": True, "xray": ""},
    {"id": "uk_wide", "label": "UK Wide (All UK)", "location": "United Kingdom", "remote": False, "xray": ""},
    {
        "id": "uk_hubs",
        "label": "UK Hubs (London / Manchester / Birmingham, hybrid or occasional travel)",
        "location": "United Kingdom",
        "remote": False,
        "xray": "(London OR Manchester OR Birmingham OR hybrid)",
    },
    {
        "id": "emea_remote",
        "label": "EMEA / Europe Remote",
        "location": "Remote",
        "remote": True,
        "xray": "(EMEA OR Europe OR UK OR remote)",
    },
    {"id": "anywhere", "label": "Anywhere / Global Remote", "location": "Remote", "remote": True, "xray": ""},
    {
        "id": "custom",
        "label": "Custom location / town / postcode",
        "location": "",
        "remote": False,
        "xray": "",
    },
)

PRESET_CHIPS: tuple[dict[str, str], ...] = (
    {
        "id": "iam",
        "label": "IAM and Identity",
        "keywords": 'IAM OR identity OR "access management" OR "Entra ID" OR SailPoint',
        "mode": "focused",
        "location": "uk_remote",
    },
    {
        "id": "grc",
        "label": "AI and Cyber Governance / GRC",
        "keywords": '"AI governance" OR "cyber security governance" OR GRC OR "information security governance" OR "risk and compliance"',
        "mode": "focused",
        "location": "uk_remote",
    },
    {
        "id": "m365",
        "label": "M365 / Entra / Intune",
        "keywords": 'M365 OR "Microsoft 365" OR "Entra ID" OR Intune OR "Office 365"',
        "mode": "focused",
        "location": "uk_remote",
    },
    {
        "id": "infra",
        "label": "IT Systems and Infrastructure",
        "keywords": '"IT systems" OR infrastructure OR "systems administrator" OR "IT support" OR "systems engineer"',
        "mode": "broad",
        "location": "south_wales",
    },
    {
        "id": "soc",
        "label": "Security Analyst / SOC / InfoSec",
        "keywords": '"security analyst" OR SOC OR InfoSec OR "cyber security analyst" OR "security operations"',
        "mode": "broad",
        "location": "uk_remote",
    },
    {
        "id": "automation",
        "label": "Automation / Python / PowerShell",
        "keywords": 'automation OR Python OR PowerShell OR "process automation" OR DevOps',
        "mode": "broad",
        "location": "uk_remote",
    },
    {
        "id": "public",
        "label": "Public Sector / Civil Service / NHS",
        "keywords": "IT OR digital OR security OR analyst",
        "mode": "broad",
        "location": "uk_wide",
    },
    {
        "id": "wide",
        "label": "Broad Tech and IT (Wide Open)",
        "keywords": "IT",
        "mode": "wide_open",
        "location": "uk_wide",
    },
)

CORE_BOARDS: tuple[str, ...] = (
    "LinkedIn",
    "Reed",
    "CWJobs",
    "Totaljobs",
    "Indeed UK",
    "Civil Service Jobs",
    "NHS Jobs",
    "Welcome to the Jungle",
    "Glassdoor UK",
    "Technojobs",
    "Adzuna",
    "Google Jobs",
)
XRAY_BOARDS: tuple[str, ...] = (
    "ATS X-Ray: Ashby",
    "ATS X-Ray: Greenhouse",
    "ATS X-Ray: Lever",
    "ATS X-Ray: Workable",
)

_XRAY_SITES = {
    "ATS X-Ray: Ashby": "jobs.ashbyhq.com",
    "ATS X-Ray: Greenhouse": "job-boards.greenhouse.io",
    "ATS X-Ray: Lever": "jobs.lever.co",
    "ATS X-Ray: Workable": "apply.workable.com",
}


def _slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (text or "").lower())).strip("-")


def _plain(keywords: str) -> str:
    """Keywords without boolean operators, for boards that treat the query as plain words."""
    text = re.sub(r"[\"()]", " ", keywords or "")
    text = re.sub(r"\b(OR|AND|NOT)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalise_mode(mode: str) -> str:
    m = (mode or "").strip().lower().replace("-", "_").replace(" ", "_")
    return m if m in {x["id"] for x in BREADTH_MODES} else DEFAULT_BREADTH


def location_choice(location_id: str) -> dict[str, Any]:
    for loc in LOCATIONS:
        if loc["id"] == location_id:
            return loc
    for loc in LOCATIONS:
        if loc["id"] == "uk_remote":
            return loc
    return LOCATIONS[0]


def broad_board_links(
    keywords: str,
    location_id: str = "uk_remote",
    remote_only: bool | None = None,
    salary_min: int | None = None,
    recent_only: bool = False,
    mode: str = DEFAULT_BREADTH,
    custom_location: str = "",
) -> list[dict[str, str]]:
    """Build live board links for the Quick Broad Search launcher.

    remote_only None means use the location default. Wide Open never applies a salary floor.
    """
    mode = normalise_mode(mode)
    kw = (keywords or "").strip()
    loc = location_choice(location_id)
    loc_text = str(loc["location"])
    remote = bool(loc["remote"]) if remote_only is None else bool(remote_only)
    custom = (custom_location or "").strip()
    if custom or location_id == "custom":
        location_id = "custom"
        loc_text = custom
        if remote_only is None:
            remote = "remote" in custom.lower()
    xray_loc = str(loc.get("xray") or "") if location_id != "custom" else ""
    sal = 0 if mode == "wide_open" else int(salary_min or 0)
    anywhere = location_id == "anywhere"

    q_bool = quote_plus(kw)
    plain = _plain(kw)
    q_plain = quote_plus(plain)
    slug_kw = _slug(plain)
    # Path based boards: remote searches use the keyword path only.
    path_loc = ""
    if not remote and loc_text and location_id not in ("uk_wide", "uk_hubs"):
        path_loc = "/in-" + _slug(loc_text)
    reed_loc = path_loc.replace("/in-", "-in-")
    text_loc = "" if remote or anywhere else loc_text
    lq = quote_plus(text_loc)

    linkedin_loc = (
        "United Kingdom" if location_id in ("uk_remote", "uk_wide") else ("" if anywhere else loc_text)
    )
    links: list[dict[str, str]] = [
        {
            "board": "LinkedIn",
            "group": "core",
            "url": "https://www.linkedin.com/jobs/search/?keywords="
            + q_bool
            + ("&location=" + quote_plus(linkedin_loc) if linkedin_loc else "")
            + ("&f_WT=2" if remote else "")
            + ("&f_TPR=r604800" if recent_only else ""),
        },
        {
            "board": "Reed",
            "group": "core",
            "url": (
                f"https://www.reed.co.uk/jobs/{slug_kw}-jobs{reed_loc}"
                if slug_kw
                else ("https://www.reed.co.uk/jobs" + ("/" + reed_loc.strip("-") if reed_loc else ""))
            )
            + _qs(
                [
                    ("salaryfrom", str(sal)) if sal else None,
                    ("remote", "true") if remote else None,
                    ("datecreatedoffset", "LastWeek") if recent_only else None,
                ]
            ),
        },
        {
            "board": "CWJobs",
            "group": "core",
            "url": (
                f"https://www.cwjobs.co.uk/jobs/{slug_kw}{path_loc}"
                if slug_kw
                else "https://www.cwjobs.co.uk/jobs" + path_loc
            )
            + _qs(
                [
                    ("salary", str(sal)) if sal else None,
                    ("salarytypeid", "1") if sal else None,
                    ("remote", "true") if remote else None,
                ]
            ),
        },
        {
            "board": "Totaljobs",
            "group": "core",
            "url": (
                f"https://www.totaljobs.com/jobs/{slug_kw}{path_loc}"
                if slug_kw
                else "https://www.totaljobs.com/jobs" + path_loc
            )
            + _qs([("salary", str(sal)) if sal else None, ("remote", "true") if remote else None]),
        },
        {
            "board": "Indeed UK",
            "group": "core",
            "url": f"https://uk.indeed.com/jobs?q={q_bool}&l={quote_plus('Remote' if remote and not text_loc else text_loc)}"
            + (f"&salary={sal}" if sal else "")
            + ("&fromage=7" if recent_only else ""),
        },
        {
            "board": "Civil Service Jobs",
            "group": "core",
            "url": f"https://www.civilservicejobs.service.gov.uk/csr/index.cgi?SID=&keywords={q_plain}"
            + (f"&location={lq}" if lq else ""),
        },
        {
            "board": "NHS Jobs",
            "group": "core",
            "url": f"https://www.jobs.nhs.uk/candidate/search/results?keyword={q_plain}&location={lq}",
        },
        {
            "board": "Welcome to the Jungle",
            "group": "core",
            "url": f"https://www.welcometothejungle.com/en/jobs?query={q_plain}"
            + ("&remote=true" if remote else ""),
        },
        {
            "board": "Glassdoor UK",
            "group": "core",
            "url": "https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword="
            + q_plain
            + ("&locKeyword=" + lq if lq else "")
            + ("&fromAge=7" if recent_only else ""),
        },
        {
            "board": "Technojobs",
            "group": "core",
            "url": "https://www.technojobs.co.uk/search.phtml?keywords="
            + q_plain
            + ("&location=" + lq if lq else "")
            + (f"&salary={sal}" if sal else ""),
        },
        {
            "board": "Adzuna",
            "group": "core",
            "url": "https://www.adzuna.co.uk/search?q="
            + q_plain
            + ("&w=" + lq if lq else "")
            + (f"&salary_from={sal}" if sal else "")
            + ("&max_days_old=7" if recent_only else ""),
        },
        {
            "board": "Google Jobs",
            "group": "core",
            "url": "https://www.google.com/search?ibp=htl;jobs&q="
            + quote_plus(
                " ".join(x for x in (plain or "jobs", text_loc or ("remote" if remote else "")) if x)
            )
            + ("&tbs=qdr:w" if recent_only else ""),
        },
    ]
    for board in XRAY_BOARDS:
        site = _XRAY_SITES[board]
        parts = [f"site:{site}"]
        if kw:
            parts.append(f"({kw})" if re.search(r"\bOR\b", kw) else kw)
        if anywhere:
            parts.append("remote")
        elif remote:
            parts.append('(UK OR "United Kingdom" OR remote)')
        elif xray_loc:
            parts.append(xray_loc)
        elif text_loc and location_id not in ("uk_wide", "uk_hubs"):
            parts.append(f'"{text_loc}"' if " " in text_loc else text_loc)
        elif location_id in ("uk_wide", "uk_hubs") and not xray_loc:
            parts.append("UK")
        query = " ".join(p for p in parts if p)
        links.append(
            {
                "board": board,
                "group": "xray",
                "url": "https://www.google.com/search?q="
                + quote(query, safe="")
                + ("&tbs=qdr:w" if recent_only else ""),
            }
        )
    return links


def _qs(pairs: list[tuple[str, str] | None]) -> str:
    items = [f"{k}={v}" for p in pairs if p for k, v in [p]]
    return ("?" + "&".join(items)) if items else ""


def launcher_config() -> dict[str, Any]:
    """Config passed to the page and the live JS updater."""
    return {
        "modes": list(BREADTH_MODES),
        "locations": list(LOCATIONS),
        "chips": list(PRESET_CHIPS),
        "salary_floor": DEFAULT_SALARY_FLOOR,
    }


__all__ = [
    "BREADTH_MODES",
    "CORE_BOARDS",
    "DEFAULT_BREADTH",
    "DEFAULT_SALARY_FLOOR",
    "LOCATIONS",
    "PRESET_CHIPS",
    "XRAY_BOARDS",
    "broad_board_links",
    "launcher_config",
    "location_choice",
    "normalise_mode",
]
