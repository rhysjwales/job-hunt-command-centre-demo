"""Job-hunt funnel analytics: stage conversion, source and role breakdowns, velocity and stalls.

Read-only analytics over the local `applications` table plus a lightweight
`application_status_history` table that SQLite triggers fill automatically on
inserts and outcome changes. Older rows have no history, so stage dates fall
back to existing columns (date_applied, outcome_date, followed_up_at) and are
left blank rather than guessed when nothing reliable exists.
"""

from __future__ import annotations

import re
import sqlite3
import statistics
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

DEFAULT_STALL_DAYS = 14
DAY_OPTIONS: tuple[str, ...] = ("all", "30", "90")
STALL_OPTIONS: tuple[int, ...] = (7, 14, 21, 30, 45, 60)

HISTORY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS application_status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL,
    from_outcome TEXT NOT NULL DEFAULT '',
    to_outcome TEXT NOT NULL DEFAULT '',
    from_status_raw TEXT NOT NULL DEFAULT '',
    to_status_raw TEXT NOT NULL DEFAULT '',
    changed_at TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'trigger',
    FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_app_status_history_app ON application_status_history(application_id);

CREATE TRIGGER IF NOT EXISTS applications_history_insert AFTER INSERT ON applications BEGIN
    INSERT INTO application_status_history (application_id, from_outcome, to_outcome, from_status_raw, to_status_raw, changed_at, origin)
    VALUES (new.id, '', new.outcome_category, '', new.status_raw, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'), 'insert');
END;

CREATE TRIGGER IF NOT EXISTS applications_history_update
AFTER UPDATE OF outcome_category, status_raw ON applications
WHEN old.outcome_category IS NOT new.outcome_category OR old.status_raw IS NOT new.status_raw
BEGIN
    INSERT INTO application_status_history (application_id, from_outcome, to_outcome, from_status_raw, to_status_raw, changed_at, origin)
    VALUES (new.id, old.outcome_category, new.outcome_category, old.status_raw, new.status_raw, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'), 'update');
END;
"""


def ensure_status_history(conn: sqlite3.Connection) -> None:
    """Create the status history table and triggers if missing (additive, idempotent)."""
    conn.executescript(HISTORY_SCHEMA_SQL)


# ---------------------------------------------------------------------------
# Stage model
# ---------------------------------------------------------------------------

RESPONSE_OUTCOMES = frozenset({"in_progress", "interview", "offer", "rejected"})
INTERVIEW_OUTCOMES = frozenset({"interview", "offer"})
CLOSED_OUTCOMES = frozenset({"withdrawn", "closed"})
OPEN_APPLIED_OUTCOMES = frozenset({"awaiting"})
OPEN_SCREEN_OUTCOMES = frozenset({"in_progress", "interview"})

RESPONSE_EVIDENCE = re.compile(
    r"\b(recruiter contact|call with|spoke (to|with)|screening questions|assessment (completed|invite)|"
    r"online (test|assessment)|invite|invited|shortlisted|rejected|unsuccessful)\b",
    re.I,
)

FUNNEL_STAGES: tuple[tuple[str, str, str], ...] = (
    ("applied", "Applied", "#38bdf8"),
    ("response", "Response / Screen", "#6366f1"),
    ("interview", "Interview", "#10b981"),
    ("offer", "Offer", "#34d399"),
)

SOURCE_LABELS = {
    "linkedin": "LinkedIn",
    "civil_service_jobs": "Civil Service Jobs",
    "reed": "Reed",
    "totaljobs": "Totaljobs",
    "indeed": "Indeed",
    "adzuna": "Adzuna",
    "workday": "Workday",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "smartrecruiters": "SmartRecruiters",
    "nhs_jobs": "NHS Jobs / Trac",
    "agency": "Agency / recruiter",
    "company_site": "Direct / company site",
    "other": "Not recorded",
}

# URL host hints used to refine vague boards (other / company site) into the real ATS.
URL_BOARD_HINTS: tuple[tuple[str, str], ...] = (
    ("greenhouse.io", "greenhouse"),
    ("lever.co", "lever"),
    ("ashbyhq.com", "ashby"),
    ("myworkdayjobs.com", "workday"),
    ("workdayjobs", "workday"),
    ("smartrecruiters.com", "smartrecruiters"),
    ("linkedin.com", "linkedin"),
    ("reed.co.uk", "reed"),
    ("totaljobs.com", "totaljobs"),
    ("indeed.", "indeed"),
    ("civilservicejobs.service.gov.uk", "civil_service_jobs"),
)

ROLE_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("iam_identity", "IAM / Identity"),
    ("entra_cloud", "Entra / Azure / Cloud"),
    ("cyber_ai_governance", "Cyber / AI Governance"),
    ("it_infrastructure", "IT / Infrastructure"),
    ("other", "Other"),
)
ROLE_CATEGORY_LABELS = dict(ROLE_CATEGORIES)

_ENTRA_CLOUD = re.compile(
    r"\b(entra|azure|cloud|intune|microsoft 365|m365|office 365|o365|aws|gcp|devops|platform engineer)\b",
    re.I,
)
_IAM = re.compile(
    r"\b(iam|idam|identity|iga|sailpoint|saviy?nt|okta|entra id|privileged access|pam|cyberark|access management|"
    r"access admin\w*|user access|rbac|pim|active directory)\b",
    re.I,
)
_CYBER = re.compile(
    r"\b(cyber\w*|infosec|information security|information assurance|security|grc|ict risk|it risk|compliance|"
    r"ai governance|ai safety|risk manager|incident response)\b",
    re.I,
)
_IT = re.compile(
    r"\b(it|ict|digital|support|service desk|servicedesk|infrastructure|systems?|sysadmin|administrator|"
    r"network|desktop|technician|engineer|technical|itsm|servicenow|trainer)\b",
    re.I,
)


def _get(row: Any, key: str, default: Any = None) -> Any:
    try:
        if isinstance(row, dict):
            return row.get(key, default)
        if key in row.keys():  # noqa: SIM118 - sqlite3.Row membership tests values, not column names
            return row[key]
    except Exception:
        return default
    return default


def parse_day(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def pct(part: int, whole: int) -> float | None:
    """Percentage rounded to 1 dp, or None when the denominator is zero (never NaN)."""
    if not whole:
        return None
    return round(100.0 * part / whole, 1)


def source_key(row: Any) -> str:
    board = str(_get(row, "source_board", "") or "other").strip().lower() or "other"
    if board in ("other", "company_site"):
        url = str(_get(row, "canonical_url", "") or "")
        host = urlparse(url).netloc.lower() if url else ""
        hay = f"{host} {url.lower()}"
        for hint, key in URL_BOARD_HINTS:
            if hint in hay:
                return key
        via = str(_get(row, "applied_via_raw", "") or "").lower()
        for hint, key in (
            ("greenhouse", "greenhouse"),
            ("lever", "lever"),
            ("ashby", "ashby"),
            ("workday", "workday"),
            ("linkedin", "linkedin"),
        ):
            if hint in via:
                return key
    return board


def source_label(key: str) -> str:
    return SOURCE_LABELS.get(key, key.replace("_", " ").title())


def role_category(row: Any) -> str:
    title = str(_get(row, "role", "") or "")
    family = str(_get(row, "role_family", "") or "other")
    if _IAM.search(title) or family in ("iam_governance", "iam_engineer_bridge", "access_admin"):
        return "iam_identity"
    if _ENTRA_CLOUD.search(title):
        return "entra_cloud"
    if family == "cyber_ai_governance" or _CYBER.search(title):
        return "cyber_ai_governance"
    if family in (
        "app_support_2nd_line",
        "general_it",
        "business_systems_analyst",
        "project_support",
    ) or _IT.search(title):
        return "it_infrastructure"
    return "other"


# ---------------------------------------------------------------------------
# Per-application stage reach and dates
# ---------------------------------------------------------------------------


def _history_for(conn: sqlite3.Connection, app_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
    out: dict[int, list[sqlite3.Row]] = {}
    if not app_ids:
        return out
    try:
        rows = conn.execute(
            "SELECT application_id, from_outcome, to_outcome, to_status_raw, changed_at, origin "
            "FROM application_status_history ORDER BY application_id, changed_at, id"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for r in rows:
        out.setdefault(int(r["application_id"]), []).append(r)
    return out


def analyse_application(row: Any, history: list[Any], today: date) -> dict[str, Any]:
    """Work out which funnel stages an application reached and when, using recorded data only."""
    outcome = str(_get(row, "outcome_category", "") or "awaiting")
    status_raw = str(_get(row, "status_raw", "") or "")
    notes = str(_get(row, "notes", "") or "")
    applied = parse_day(_get(row, "date_applied"))
    outcome_day = parse_day(_get(row, "outcome_date"))

    seen_outcomes = {outcome}
    hist_first: dict[str, date] = {}
    last_change: date | None = None
    for h in history:
        to = str(_get(h, "to_outcome", "") or "")
        seen_outcomes.add(to)
        if str(_get(h, "origin", "")) == "update":
            d = parse_day(_get(h, "changed_at"))
            if d is not None:
                last_change = d if last_change is None else max(last_change, d)
                if to and to not in hist_first:
                    hist_first[to] = d

    text = f"{status_raw}\n{notes}"
    offer = "offer" in seen_outcomes
    # Interview counts only explicit Interview/Offer status, now or recorded in status history.
    # Free-text notes on closed, rejected or withdrawn roles are never used to infer an interview.
    interview = offer or bool(seen_outcomes & INTERVIEW_OUTCOMES)
    responded = interview or bool(seen_outcomes & RESPONSE_OUTCOMES) or bool(RESPONSE_EVIDENCE.search(text))
    rejected = "rejected" in seen_outcomes or outcome == "rejected"

    def valid(d: date | None) -> date | None:
        if d is None or d > today:
            return None
        if applied is not None and d < applied:
            return None
        return d

    # First response date
    resp_candidates = [valid(hist_first.get(o)) for o in ("in_progress", "interview", "offer", "rejected")]
    if outcome in RESPONSE_OUTCOMES:
        resp_candidates.append(valid(outcome_day))
    resp_dates = [d for d in resp_candidates if d is not None]
    response_at = min(resp_dates) if (responded and resp_dates) else None

    # Interview date
    int_candidates = [valid(hist_first.get(o)) for o in ("interview", "offer")]
    if outcome in INTERVIEW_OUTCOMES:
        int_candidates.append(valid(outcome_day))
    int_dates = [d for d in int_candidates if d is not None]
    interview_at = min(int_dates) if (interview and int_dates) else None

    offer_candidates = [valid(hist_first.get("offer"))]
    if outcome == "offer":
        offer_candidates.append(valid(outcome_day))
    off_dates = [d for d in offer_candidates if d is not None]
    offer_at = min(off_dates) if (offer and off_dates) else None

    rej_candidates = [valid(hist_first.get("rejected"))]
    if outcome == "rejected":
        rej_candidates.append(valid(outcome_day))
    rej_dates = [d for d in rej_candidates if d is not None]
    rejected_at = min(rej_dates) if (outcome == "rejected" and rej_dates) else None

    last_activity = applied
    for d in (
        response_at,
        interview_at,
        offer_at,
        rejected_at,
        last_change,
        valid(parse_day(_get(row, "followed_up_at"))),
    ):
        if d is not None and (last_activity is None or d > last_activity):
            last_activity = d

    return {
        "id": int(_get(row, "id", 0) or 0),
        "employer": str(_get(row, "employer", "") or ""),
        "role": str(_get(row, "role", "") or ""),
        "outcome": outcome,
        "applied_at": applied,
        "responded": responded,
        "interview": interview,
        "offer": offer,
        "rejected": rejected,
        "response_at": response_at,
        "interview_at": interview_at,
        "offer_at": offer_at,
        "rejected_at": rejected_at,
        "last_activity": last_activity,
        "followed_up": bool(_get(row, "followed_up_at")),
        "source": source_key(row),
        "category": role_category(row),
        "closed": outcome in CLOSED_OUTCOMES or str(_get(row, "kanban_stage", "") or "") == "not_applying",
    }


def _days_between(a: date | None, b: date | None) -> int | None:
    if a is None or b is None or b < a:
        return None
    return (b - a).days


def _summary(values: list[int]) -> dict[str, Any]:
    if not values:
        return {"median": None, "average": None, "n": 0}
    return {
        "median": round(float(statistics.median(values)), 1),
        "average": round(sum(values) / len(values), 1),
        "n": len(values),
    }


def _is_stalled(a: dict[str, Any], today: date, stall_days: int) -> tuple[bool, str, int | None]:
    """Return (stalled, stage label, days since last activity) for open applications."""
    if a["closed"] or a["offer"] or a["outcome"] == "rejected":
        return False, "", None
    if a["outcome"] == "no_response":
        ref = a["last_activity"]
        return True, "Applied", (today - ref).days if ref else None
    if a["outcome"] in OPEN_APPLIED_OUTCOMES and not a["responded"]:
        stage = "Applied"
    elif a["outcome"] in OPEN_SCREEN_OUTCOMES or (a["responded"] and not a["interview"]) or a["interview"]:
        if a["outcome"] not in OPEN_SCREEN_OUTCOMES and not a["responded"]:
            return False, "", None
        stage = "Interview" if a["interview"] else "Screen"
    else:
        return False, "", None
    ref = a["last_activity"]
    if ref is None:
        return False, stage, None
    days = (today - ref).days
    return days > stall_days, stage, days


def _group_rows(items: list[dict[str, Any]], key: str, labeller: Any) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for a in items:
        groups.setdefault(a[key], []).append(a)
    rows = []
    for k, members in groups.items():
        n = len(members)
        resp = sum(1 for m in members if m["responded"])
        inter = sum(1 for m in members if m["interview"])
        offers = sum(1 for m in members if m["offer"])
        ttr = [d for m in members if (d := _days_between(m["applied_at"], m["response_at"])) is not None]
        s = _summary(ttr)
        rows.append(
            {
                "key": k,
                "label": labeller(k),
                "applications": n,
                "responses": resp,
                "interviews": inter,
                "offers": offers,
                "rejections": sum(1 for m in members if m["outcome"] == "rejected"),
                "response_rate": pct(resp, n),
                "interview_rate": pct(inter, n),
                "offer_rate": pct(offers, n),
                "median_time_to_reply": s["median"],
                "avg_time_to_reply": s["average"],
                "time_to_reply_n": s["n"],
            }
        )
    rows.sort(key=lambda r: (-int(r["applications"]), str(r["label"])))
    top = max((int(r["applications"]) for r in rows), default=0) or 1
    for r in rows:
        r["width_pct"] = round(100.0 * int(r["applications"]) / top, 1)
        r["resp_width_pct"] = round(100.0 * int(r["responses"]) / top, 1)
    return rows


def normalise_days(days: Any) -> str:
    d = str(days or "all").strip().lower()
    return d if d in DAY_OPTIONS else "all"


def normalise_stall_days(value: Any) -> int:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_STALL_DAYS
    return n if 1 <= n <= 365 else DEFAULT_STALL_DAYS


def compute_funnel(
    conn: sqlite3.Connection,
    *,
    days: Any = "all",
    source: str = "",
    category: str = "",
    stall_days: Any = DEFAULT_STALL_DAYS,
    today: date | None = None,
) -> dict[str, Any]:
    ref = today or datetime.now(UTC).date()
    days_key = normalise_days(days)
    stall = normalise_stall_days(stall_days)
    source = (source or "").strip().lower()
    category = (category or "").strip().lower()

    rows = conn.execute("SELECT * FROM applications").fetchall()
    history = _history_for(conn, [int(r["id"]) for r in rows])
    analysed = [analyse_application(r, history.get(int(r["id"]), []), ref) for r in rows]

    # Filter option lists come from all applications so the dropdowns stay stable.
    all_sources = sorted({a["source"] for a in analysed}, key=source_label)
    source_options = [{"key": k, "label": source_label(k)} for k in all_sources]
    present_cats = {a["category"] for a in analysed}
    category_options = [
        {"key": k, "label": v} for k, v in ROLE_CATEGORIES if k in present_cats or k == category
    ]

    if days_key != "all":
        cutoff = ref - timedelta(days=int(days_key))
        analysed = [a for a in analysed if a["applied_at"] is not None and a["applied_at"] >= cutoff]
    if source:
        analysed = [a for a in analysed if a["source"] == source]
    if category:
        analysed = [a for a in analysed if a["category"] == category]

    total = len(analysed)
    counts = {
        "applied": total,
        "response": sum(1 for a in analysed if a["responded"]),
        "interview": sum(1 for a in analysed if a["interview"]),
        "offer": sum(1 for a in analysed if a["offer"]),
    }
    funnel = []
    prev_key = None
    top = counts["applied"] or 1
    for key, label, colour in FUNNEL_STAGES:
        c = counts[key]
        prev: int | None = counts[prev_key] if prev_key else None
        funnel.append(
            {
                "key": key,
                "label": label,
                "count": c,
                "cumulative_pct": pct(c, counts["applied"])
                if key != "applied"
                else (100.0 if total else None),
                "step_pct": pct(c, prev) if prev is not None else None,
                "step_from": prev_key,
                "drop": (prev - c) if prev is not None else None,
                "width_pct": round(100.0 * c / top, 1),
                "colour": colour,
            }
        )
        prev_key = key

    rejected = sum(1 for a in analysed if a["outcome"] == "rejected")
    stalled_rows = []
    ghosted = 0
    for a in analysed:
        stalled, stage, idle = _is_stalled(a, ref, stall)
        if a["outcome"] == "no_response" or stalled:
            ghosted += 1
        if idle is not None and idle > 180:
            continue
        if stalled and stage in ("Applied", "Screen"):
            stalled_rows.append(
                {
                    "id": a["id"],
                    "employer": a["employer"],
                    "role": a["role"],
                    "stage": stage,
                    "source": source_label(a["source"]),
                    "category": ROLE_CATEGORY_LABELS.get(a["category"], a["category"]),
                    "date_applied": a["applied_at"].isoformat() if a["applied_at"] else "",
                    "days_since_applied": (ref - a["applied_at"]).days if a["applied_at"] else None,
                    "days_idle": idle,
                    "followed_up": a["followed_up"],
                    "no_response_marked": a["outcome"] == "no_response",
                }
            )
    stalled_rows.sort(key=lambda r: (-(r["days_idle"] or 0), r["employer"]))

    side = [
        {
            "key": "rejected",
            "label": "Rejected",
            "count": rejected,
            "pct": pct(rejected, total),
            "colour": "#ef4444",
        },
        {
            "key": "ghosted",
            "label": f"Ghosted / Stalled (over {stall} days)",
            "count": ghosted,
            "pct": pct(ghosted, total),
            "colour": "#f59e0b",
        },
    ]

    # Biggest bottleneck: the step with the lowest step conversion (ties go to the earlier step).
    bottleneck: dict[str, Any] | None = None
    if total:
        steps = [f for f in funnel[1:] if f["step_pct"] is not None]
        if steps:
            worst = min(steps, key=lambda f: _as_float(f["step_pct"]))
            from_label = dict((k, lbl) for k, lbl, _ in FUNNEL_STAGES)[str(worst["step_from"])]
            bottleneck = {
                "from": worst["step_from"],
                "to": worst["key"],
                "from_label": from_label,
                "to_label": worst["label"],
                "step_pct": worst["step_pct"],
                "drop": worst["drop"],
                "text": (
                    f"{from_label} to {worst['label']}: only {worst['step_pct']}% move forward "
                    f"({worst['drop']} of {counts[str(worst['step_from'])]} did not)."
                ),
            }

    def vel(pairs: list[tuple[date | None, date | None]], eligible: int) -> dict[str, Any]:
        vals = [d for p in pairs if (d := _days_between(*p)) is not None]
        s = _summary(vals)
        s["eligible"] = eligible
        s["missing"] = max(0, eligible - len(vals))
        return s

    velocity = [
        {
            "key": "applied_to_response",
            "label": "Applied to first response",
            **vel(
                [(a["applied_at"], a["response_at"]) for a in analysed if a["responded"]], counts["response"]
            ),
        },
        {
            "key": "response_to_interview",
            "label": "First response to interview",
            **vel(
                [(a["response_at"], a["interview_at"]) for a in analysed if a["interview"]],
                counts["interview"],
            ),
        },
        {
            "key": "interview_to_offer",
            "label": "Interview to offer",
            **vel([(a["interview_at"], a["offer_at"]) for a in analysed if a["offer"]], counts["offer"]),
        },
        {
            "key": "applied_to_rejection",
            "label": "Applied to rejection",
            **vel(
                [(a["applied_at"], a["rejected_at"]) for a in analysed if a["outcome"] == "rejected"],
                rejected,
            ),
        },
    ]

    # Biggest bottleneck: the step that loses the most applications in absolute terms (ties go to the
    # earlier step). The lowest percentage alone would almost always flag Interview to Offer.
    actionable: dict[str, Any] | None = None
    steps = [f for f in funnel[1:] if f["step_pct"] is not None]
    if total and steps:
        pick = steps[0]
        for f in steps[1:]:
            if _as_int(f["drop"]) > _as_int(pick["drop"]):
                pick = f
        labels = dict((k, lbl) for k, lbl, _ in FUNNEL_STAGES)
        from_label = labels[str(pick["step_from"])]
        actionable = {
            "from": pick["step_from"],
            "to": pick["key"],
            "from_label": from_label,
            "to_label": pick["label"],
            "step_pct": pick["step_pct"],
            "drop": pick["drop"],
            "text": (
                f"{from_label} to {pick['label']}: {pick['step_pct']}% move forward, "
                f"so {pick['drop']} of {counts[str(pick['step_from'])]} did not progress."
            ),
        }
    weakest = bottleneck
    bottleneck = actionable

    history_rows = sum(len(v) for v in history.values())
    return {
        "filters": {
            "days": days_key,
            "source": source,
            "category": category,
            "stall_days": stall,
            "as_of": ref.isoformat(),
        },
        "options": {
            "days": [
                {"key": "all", "label": "All time"},
                {"key": "30", "label": "Last 30 days"},
                {"key": "90", "label": "Last 90 days"},
            ],
            "sources": source_options,
            "categories": category_options,
            "stall_days": sorted(set(STALL_OPTIONS) | {stall}),
        },
        "total_applications": total,
        "funnel": funnel,
        "side": side,
        "bottleneck": bottleneck,
        "weakest_step": weakest,
        "rates": {
            "response_rate": pct(counts["response"], total),
            "interview_rate": pct(counts["interview"], total),
            "offer_rate": pct(counts["offer"], total),
            "rejection_rate": pct(rejected, total),
        },
        "by_source": _group_rows(analysed, "source", source_label),
        "by_category": _group_rows(analysed, "category", lambda k: ROLE_CATEGORY_LABELS.get(k, k)),
        "velocity": velocity,
        "stalled": stalled_rows,
        "history_rows": history_rows,
    }
