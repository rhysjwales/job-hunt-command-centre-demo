"""Deterministic fit scoring and red-flag detection for Alex Morgan."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any

from app.config import Settings, get_settings, load_profile, load_scoring
from app.db import utc_now_iso
from app.engine.gemini import score_job_with_gemini
from app.engine.normalize import (
    classify_role_family,
    clean_generated_text,
    detect_out_of_scope,
    detect_work_mode,
    is_aftermarket_iam,
    is_uk_location,
    normalise_source_board,
)

# Keywords relevant to each target role family (so unrelated titles never collect huge IAM/security bonuses)
_CORE_SHARED_KEYWORDS = {
    "servicenow",
    "powershell",
    "sql",
    "sc clearance",
    "security check",
    "financial services",
    "stakeholder workshops",
}

FAMILY_RELEVANT_KEYWORDS: dict[str, set[str]] = {
    "iam_governance": {
        "sailpoint",
        "identityiq",
        "iam",
        "identity and access",
        "access governance",
        "rbac",
        "jml",
        "joiner mover leaver",
        "entra id",
        "active directory",
        "osirium",
        "pam",
        "privileged access",
        "access review",
        "access certification",
        "audit evidence",
        "application onboarding",
    }
    | _CORE_SHARED_KEYWORDS,
    "iam_engineer_bridge": {
        "sailpoint",
        "identityiq",
        "iam",
        "identity and access",
        "access governance",
        "rbac",
        "jml",
        "joiner mover leaver",
        "entra id",
        "active directory",
        "osirium",
        "pam",
        "privileged access",
        "application onboarding",
    }
    | _CORE_SHARED_KEYWORDS,
    "access_admin": {
        "iam",
        "identity and access",
        "access governance",
        "rbac",
        "jml",
        "joiner mover leaver",
        "entra id",
        "active directory",
        "osirium",
        "pam",
        "privileged access",
        "access review",
        "access certification",
        "application onboarding",
        "sailpoint",
        "identityiq",
    }
    | _CORE_SHARED_KEYWORDS,
    "cyber_ai_governance": {
        "ai governance",
        "cyber governance",
        "audit evidence",
        "access review",
        "access certification",
        "access governance",
        "iam",
        "identity and access",
        "rbac",
        "entra id",
        "active directory",
        "privileged access",
        "pam",
    }
    | _CORE_SHARED_KEYWORDS,
    "business_systems_analyst": {
        "business analyst",
        "systems analyst",
        "stakeholder workshops",
        "application onboarding",
        "audit evidence",
        "rbac",
        "jml",
        "iam",
        "identity and access",
        "entra id",
    }
    | _CORE_SHARED_KEYWORDS,
    "app_support_2nd_line": {
        "2nd line",
        "second line",
        "application support",
        "active directory",
        "entra id",
        "application onboarding",
        "rbac",
        "jml",
        "iam",
        "identity and access",
        "osirium",
        "pam",
        "sailpoint",
        "identityiq",
    }
    | _CORE_SHARED_KEYWORDS,
    "project_support": {
        "stakeholder workshops",
        "application onboarding",
        "audit evidence",
        "business analyst",
        "systems analyst",
        "iam",
        "identity and access",
    }
    | _CORE_SHARED_KEYWORDS,
    "general_it": {
        "active directory",
        "entra id",
        "2nd line",
        "second line",
        "application support",
        "application onboarding",
        "rbac",
        "jml",
        "iam",
        "identity and access",
    }
    | _CORE_SHARED_KEYWORDS,
    "other": set(),
}


@dataclass
class RedFlag:
    code: str
    severity: str  # hard | soft
    label: str
    evidence: str


@dataclass
class ScoreResult:
    fit_score: int
    recommendation: str
    role_family: str
    reasons: list[str]
    red_flags: list[RedFlag]
    matched_keywords: list[str]
    missing_keywords: list[str]
    scoring_method: str = "deterministic"


def _snippet(text: str, start: int, end: int, radius: int = 65) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    frag = re.sub(r"\s+", " ", text[lo:hi]).strip()
    return clean_generated_text(frag)


def _detect_red_flags(
    title: str,
    location: str,
    work_mode: str,
    description: str,
    liveness_status: str,
    profile: dict[str, Any],
) -> list[RedFlag]:
    flags: list[RedFlag] = []
    seen_codes: set[str] = set()

    def add(code: str, severity: str, label: str, evidence: str) -> None:
        if code not in seen_codes:
            seen_codes.add(code)
            flags.append(
                RedFlag(code=code, severity=severity, label=label, evidence=clean_generated_text(evidence))
            )

    combined = f"{title}\n{location}\n{description}"
    loc_low = (location or "").lower()
    title_low = (title or "").lower()
    desc = description or ""

    # 1. Closed job
    if liveness_status == "closed":
        add("closed_job", "hard", "Vacancy closed", "Liveness check marked this role as closed.")

    # 2. Non-UK role
    if not is_uk_location(location, description=description):
        add("non_uk", "hard", "Non-UK location", f"Location: {location or 'Unknown'}")

    # 3. Own car / vehicle / multi-site driving required (do NOT confuse with driving licence alone)
    car_patterns = [
        r"\b(?:own\s+(?:car|vehicle|transport)|access\s+to\s+(?:a|your\s+own|own)\s+(?:car|vehicle)|must\s+(?:have|own)\s+a\s+(?:car|vehicle)|use\s+of\s+(?:a|own)\s+vehicle)\b",
        r"\b(?:driving\s+between\s+sites|travel\s+(?:between|across)\s+(?:multiple\s+)?sites|regular\s+driving\s+to\s+client\s+sites|field[\s-]*based\s+engineer)\b",
    ]
    for pat in car_patterns:
        m = re.search(pat, combined, flags=re.I)
        if m:
            add(
                "own_car_required",
                "hard",
                "Own car or multi-site driving required",
                _snippet(combined, m.start(), m.end()),
            )
            break

    # 4. Night shifts or 24/7 rotas that include nights. Daytime on-call is fine.
    shift_patterns = [
        r"\b(?:night\s+shifts?|overnight\s+shifts?|nights?\s+rota|including\s+nights|24/7\s+(?:rota|shift|support)|24x7\s+(?:rota|shift|support))\b",
    ]
    for pat in shift_patterns:
        m = re.search(pat, combined, flags=re.I)
        if m:
            add(
                "shifts_or_oncall",
                "hard",
                "Night shifts or 24/7 rota that includes nights",
                _snippet(combined, m.start(), m.end()),
            )
            break

    # 5. Frequent London / distant hybrid (> 2 days/month) or 5 days onsite outside South Wales
    loc_prefs = profile.get("location_preferences", {})
    sw_hubs = [
        h.lower() for h in loc_prefs.get("south_wales_hubs", []) + loc_prefs.get("south_wales_secondary", [])
    ]
    bristol_hubs = [h.lower() for h in loc_prefs.get("bristol_hubs", [])]
    distant_hubs = [h.lower() for h in loc_prefs.get("occasional_travel_hubs", [])]

    in_sw = any(h in loc_low for h in sw_hubs)
    in_bristol = any(h in loc_low for h in bristol_hubs)
    in_distant = any(h in loc_low for h in distant_hubs)

    # Check explicit days-per-week in office outside South Wales / Bristol
    m_days_wk = re.search(
        r"\b([2-5]|two|three|four|five)\s*(?:to\s*[3-5]\s*)?days?\s*(?:a|per|/)\s*(?:week|wk)\s*(?:in\s+(?:the\s+|our\s+)?(?:office|london|manchester|birmingham|leeds|edinburgh|reading)|on[\s-]*site|onsite)\b",
        combined,
        flags=re.I,
    )
    m_office_days = re.search(
        r"\b(?:london|manchester|birmingham|leeds|edinburgh|glasgow|reading)[^.\n]{0,40}\b([2-5]|two|three|four|five)\s*days?\s*(?:a|per|/)\s*(?:week|wk)\b",
        combined,
        flags=re.I,
    )
    m_distant_freq = m_days_wk or m_office_days
    if m_distant_freq and in_distant and not in_sw and not in_bristol and "remote" not in loc_low:
        add(
            "frequent_distant_hybrid",
            "hard",
            "Frequent hybrid outside South Wales or Bristol (>2 days/month)",
            _snippet(combined, m_distant_freq.start(), m_distant_freq.end()),
        )
    elif in_distant and not in_sw and not in_bristol and work_mode == "onsite":
        add(
            "distant_onsite",
            "hard",
            "Onsite role outside South Wales",
            f"Location '{location}' with onsite work pattern.",
        )
    elif (
        not in_sw
        and not in_bristol
        and work_mode == "onsite"
        and loc_low
        and "remote" not in loc_low
        and "uk" not in loc_low
    ):
        # 5 days onsite in another UK city outside South Wales/Bristol
        m_5d = re.search(
            r"\b(5\s*days?\s*(?:a|per|/)?\s*week|fully\s+on[\s-]*site|office[\s-]*based)\b",
            combined,
            flags=re.I,
        )
        ev = (
            _snippet(combined, m_5d.start(), m_5d.end())
            if m_5d
            else f"Onsite outside South Wales: {location}"
        )
        add("distant_onsite", "hard", "5 days onsite outside South Wales", ev)

    # 6. Senior software developer / heavy commercial coding
    dev_title_pat = re.compile(
        r"\b(senior\s+software|staff\s+software|principal\s+software|lead\s+software|senior\s+backend|senior\s+frontend|senior\s+full[\s-]*stack|senior\s+staff|principal\s+engineer|staff\s+engineer|staff\s+platform|staff\s+backend|staff\s+product\s+security|staff\s+security|software\s+developer|backend\s+engineer|frontend\s+engineer|ios\s+engineer|android\s+engineer|machine\s+learning\s+engineer|java/kotlin\s+software)\b",
        flags=re.I,
    )
    m_dev_title = dev_title_pat.search(title)
    if m_dev_title:
        add(
            "senior_software_dev",
            "hard",
            "Senior software developer or heavy engineering role",
            f"Title: {title}",
        )
    else:
        m_dev_desc = re.search(
            r"\b(?:[4-9]\+?\s+years?\s+(?:of\s+)?commercial\s+(?:software\s+)?(?:development|coding|programming)|production\s+(?:java|golang|rust|c\+\+|scala|typescript)\s+(?:development|engineering)|beanshell\s+development|custom\s+sailpoint\s+connector\s+development)\b",
            desc,
            flags=re.I,
        )
        if m_dev_desc:
            add(
                "senior_software_dev",
                "hard",
                "Heavy commercial software development required",
                _snippet(desc, m_dev_desc.start(), m_dev_desc.end()),
            )

    # 7. Non-hands-on people manager / Head of / Director / VP
    mgr_title_pat = re.compile(
        r"\b(head\s+of|co[\s-]*head|vp\b|vice\s+president|director\b|associate\s+director|engineering\s+manager|people\s+manager|team\s+lead|line\s+manager)\b",
        flags=re.I,
    )
    m_mgr = mgr_title_pat.search(title)
    if m_mgr:
        add(
            "people_manager",
            "hard",
            "People manager, Team Lead, Director, or Head of role",
            f"Title: {title}",
        )
    else:
        m_mgr_desc = re.search(
            r"\b(?:direct\s+line\s+management\s+of\s+a\s+team|manage\s+a\s+team\s+of\s+\d+|non[\s-]*hands[\s-]*on\s+manager)\b",
            desc,
            flags=re.I,
        )
        if m_mgr_desc:
            add(
                "people_manager",
                "soft",
                "People management focus",
                _snippet(desc, m_mgr_desc.start(), m_mgr_desc.end()),
            )

    # 8. DV clearance required (SC clearance is OK and noted positively, DV is a hard red flag)
    m_dv = re.search(
        r"\b(developed\s+vetting|dv\s+clearance|dv\s+cleared|hold\s+(?:active\s+)?dv)\b", combined, flags=re.I
    )
    if m_dv:
        add(
            "dv_clearance_required",
            "hard",
            "DV clearance required",
            _snippet(combined, m_dv.start(), m_dv.end()),
        )

    # 9. Soft red flags: senior/staff/principal/lead/manager title stretch, Welsh essential, Okta-only, CISSP mandatory
    if (
        re.search(r"\b(senior|staff|principal|lead|manager)\b", title_low)
        and "senior_software_dev" not in seen_codes
        and "people_manager" not in seen_codes
    ):
        add(
            "senior_level",
            "soft",
            "Seniority stretch (Alex is mid-level)",
            f"Title indicates senior/lead/manager level: {title}",
        )

    m_welsh = re.search(
        r"\b(welsh\s+(?:language\s+)?(?:essential|required|fluent)|fluent\s+(?:in\s+)?welsh)\b",
        desc,
        flags=re.I,
    )
    if m_welsh:
        add(
            "welsh_essential",
            "soft",
            "Welsh language listed as essential",
            _snippet(desc, m_welsh.start(), m_welsh.end()),
        )

    m_okta = re.search(
        r"\b(okta\s+(?:administrator|engineer|specialist)|extensive\s+(?:hands[\s-]*on\s+)?okta)\b",
        combined,
        flags=re.I,
    )
    if m_okta:
        add(
            "never_claim_okta",
            "soft",
            "Requires hands-on Okta (not in Alex's experience)",
            _snippet(combined, m_okta.start(), m_okta.end()),
        )

    m_certs = re.search(
        r"\b((?:cissp|cism|crisc)\s+(?:essential|required|mandatory)|must\s+hold\s+(?:cissp|cism|crisc))\b",
        desc,
        flags=re.I,
    )
    if m_certs:
        add(
            "unheld_cert_essential",
            "soft",
            "Requires certification not held (CISSP/CISM/CRISC)",
            _snippet(desc, m_certs.start(), m_certs.end()),
        )

    return flags


def _score_location(
    location: str,
    work_mode: str,
    description: str,
    profile: dict[str, Any],
    loc_weights: dict[str, int],
) -> tuple[int, str]:
    loc_low = (location or "").lower()
    desc_low = (description or "").lower()[:2500]
    prefs = profile.get("location_preferences", {})
    sw_primary = [h.lower() for h in prefs.get("south_wales_hubs", [])]
    sw_secondary = [h.lower() for h in prefs.get("south_wales_secondary", [])]
    bristol = [h.lower() for h in prefs.get("bristol_hubs", [])]
    distant = [h.lower() for h in prefs.get("occasional_travel_hubs", [])]

    if not is_uk_location(location, description=description):
        return (int(loc_weights.get("non_uk", -50)), f"Non-UK location ({location})")

    if work_mode == "remote" or "remote" in loc_low:
        return (int(loc_weights.get("remote_uk", 18)), "Remote UK role (ideal from Riverdale XX1)")

    if any(h in loc_low for h in sw_primary):
        return (
            int(loc_weights.get("south_wales_hub", 16)),
            f"South Wales hub ({location}), train/bus reachable from Riverdale",
        )

    if any(h in loc_low for h in bristol):
        return (
            int(loc_weights.get("bristol_hybrid", 11)),
            f"Bristol hub ({location}), reachable by train from Riverdale",
        )

    if any(h in loc_low for h in sw_secondary):
        return (
            int(loc_weights.get("south_wales_secondary", 6)),
            f"South Wales secondary hub ({location}); check public transport commute time from Riverdale",
        )

    if any(h in loc_low for h in distant):
        if re.search(r"\b(1|2|one|two)\s*(?:to\s*2\s*)?days?\s*(?:a|per|/)\s*month\b", desc_low):
            return (
                int(loc_weights.get("distant_occasional_hybrid", 4)),
                f"Occasional hub travel ({location}, max 1 to 2 days per month)",
            )
        if work_mode == "onsite":
            return (int(loc_weights.get("distant_onsite", -26)), f"Onsite outside South Wales ({location})")
        return (
            int(loc_weights.get("distant_hybrid_frequent", -18)),
            f"Distant hybrid location ({location}); confirm travel frequency",
        )

    return (int(loc_weights.get("unknown_uk", 2)), f"UK location ({location or 'unspecified'})")


def _currency_symbol(currency: str) -> str:
    c = (currency or "GBP").upper()
    if c == "USD":
        return "$"
    if c == "EUR":
        return "€"
    return "£"


def _to_approx_gbp(amount: float, currency: str) -> float:
    c = (currency or "GBP").upper()
    if c == "USD":
        return amount * 0.78
    if c == "EUR":
        return amount * 0.85
    return amount


def _score_salary(
    salary_min: float | None,
    salary_max: float | None,
    salary_period: str,
    salary_currency: str,
    salary_estimated: bool,
    sal_weights: dict[str, int],
) -> tuple[int, str, RedFlag | None]:
    ref_max = salary_max if salary_max is not None else salary_min
    ref_min = salary_min if salary_min is not None else salary_max
    if ref_max is None or ref_min is None:
        return (int(sal_weights.get("not_listed", 0)), "Salary not listed (not penalised)", None)

    sym = _currency_symbol(salary_currency)
    est_tag = " (API estimate)" if salary_estimated else ""

    if salary_period == "day":
        gbp_ref = _to_approx_gbp(ref_max, salary_currency)
        if 350 <= gbp_ref <= 550:
            return (
                int(sal_weights.get("target_contract_350_to_550", 10)),
                f"Contract day rate within target band ({sym}{int(ref_max)}/day{est_tag})",
                None,
            )
        return (
            int(sal_weights.get("outside_contract_band", -4)),
            f"Contract day rate outside £350 to £550/day target band ({sym}{int(ref_max)}/day{est_tag})",
            None,
        )

    if salary_period == "hour":
        approx_day = _to_approx_gbp(ref_max, salary_currency) * 7.5
        if 350 <= approx_day <= 550:
            return (
                int(sal_weights.get("target_contract_350_to_550", 10)),
                f"Hourly rate (~£{int(approx_day)}/day{est_tag}) in target range",
                None,
            )
        return (0, f"Hourly rate {sym}{ref_max:.2f}/hr{est_tag}", None)

    # Annual salary: check above-band seniority stretch using salary minimum (or ref if single figure)
    gbp_min = _to_approx_gbp(ref_min, salary_currency)
    gbp_max = _to_approx_gbp(ref_max, salary_currency)
    range_str = (
        f"{sym}{int(ref_min):,}-{sym}{int(ref_max):,}" if ref_min != ref_max else f"{sym}{int(ref_max):,}"
    )

    if gbp_min > 90000:
        flag = RedFlag(
            code="pay_far_above_band",
            severity="soft",
            label="Pay above target band (likely senior)",
            evidence=f"Published annual minimum {range_str} exceeds £90k (Alex's target is £32k to £60k).",
        )
        return (
            int(sal_weights.get("far_above_band_90k_plus", -22)),
            f"Pay far above target band ({range_str}{est_tag}, likely senior/executive)",
            flag,
        )
    if gbp_min > 65000:
        flag = RedFlag(
            code="pay_above_band",
            severity="soft",
            label="Pay above target band (likely senior)",
            evidence=f"Published annual minimum {range_str} exceeds £65k (Alex's target is £32k to £60k).",
        )
        return (
            int(sal_weights.get("above_band_65k_to_90k", -10)),
            f"Pay above target band ({range_str}{est_tag}, likely senior)",
            flag,
        )
    if gbp_max >= 40000:
        return (
            int(sal_weights.get("priority_permanent_40k_plus", 12)),
            f"Priority salary band ({range_str}{est_tag})",
            None,
        )
    if gbp_max >= 30000:
        return (
            int(sal_weights.get("target_permanent_30k_to_40k", 8)),
            f"Target salary band ({range_str}{est_tag})",
            None,
        )
    if gbp_max >= 25000:
        return (
            int(sal_weights.get("training_only_25k_to_30k", -2)),
            f"Training role only salary band ({range_str}, £25k to £30k{est_tag})",
            None,
        )
    return (
        int(sal_weights.get("low_permanent_under_25k", -14)),
        f"Low salary (under £25k: {range_str}{est_tag})",
        None,
    )


def score_job_dict(
    job: dict[str, Any],
    profile: dict[str, Any] | None = None,
    scoring: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> ScoreResult:
    """Deterministically score a job dictionary against Alex's profile and scoring weights."""
    prof = profile if profile is not None else load_profile(settings)
    cfg = scoring if scoring is not None else load_scoring(settings)

    title = str(job.get("title") or "")
    location = str(job.get("location") or "")
    description = str(job.get("description") or "")
    source = str(job.get("source") or "")
    liveness_status = str(job.get("liveness_status") or "unknown")
    dedupe_status = str(job.get("dedupe_status") or "new")
    dedupe_override = bool(job.get("dedupe_override"))

    work_mode = str(job.get("work_mode") or "") or detect_work_mode(location, description)
    role_family = classify_role_family(title, description)
    oos_reason = detect_out_of_scope(title, description)
    aftermarket_collision = is_aftermarket_iam(title, description)

    score = int(cfg.get("base_score", 40))
    reasons: list[str] = []

    # 1. Role family weight
    fam_weights: dict[str, int] = cfg.get("role_family_weights", {})
    fam_delta = int(fam_weights.get(role_family, 0))
    score += fam_delta
    reasons.append(f"Role family '{role_family.replace('_', ' ')}' ({fam_delta:+d})")

    if oos_reason is not None:
        reasons.append(f"Outside target role families ({oos_reason.replace('_', ' ')})")

    # 2. Location weight
    loc_delta, loc_reason = _score_location(
        location, work_mode, description, prof, cfg.get("location_weights", {})
    )
    score += loc_delta
    reasons.append(f"{loc_reason} ({loc_delta:+d})")

    # 3. Salary weight (never drops null salary; penalises above-band senior pay)
    sal_delta, sal_reason, sal_flag = _score_salary(
        job.get("salary_min"),
        job.get("salary_max"),
        str(job.get("salary_period") or "unknown"),
        str(job.get("salary_currency") or "GBP"),
        bool(job.get("salary_estimated")),
        cfg.get("salary_weights", {}),
    )
    score += sal_delta
    reasons.append(f"{sal_reason} ({sal_delta:+d})")

    # 4. Source board weight
    board = normalise_source_board(source)
    board_weights: dict[str, int] = cfg.get("source_board_weights", {})
    board_delta = int(board_weights.get(board, 0))
    if board_delta != 0:
        score += board_delta
        reasons.append(f"Source board '{board}' ({board_delta:+d})")

    # 5. Keyword matches scoped to the title's role family (preventing unrelated titles getting IAM bonuses)
    text_low = f"{title}\n{description}".lower()
    kw_weights: dict[str, int] = cfg.get("keyword_weights", {})
    allowed_kws = FAMILY_RELEVANT_KEYWORDS.get(role_family, set())
    matched_kw: list[str] = []
    kw_points = 0
    if oos_reason is None and allowed_kws:
        for kw, weight in kw_weights.items():
            kw_low = kw.lower()
            if kw_low not in allowed_kws:
                continue
            if aftermarket_collision and kw_low in ("iam", "identity and access"):
                continue
            if re.search(rf"\b{re.escape(kw_low)}\b", text_low):
                matched_kw.append(kw)
                kw_points += int(weight)
    # Cap keyword bonus sensibly so description terms complement rather than override title/location
    capped_kw = min(kw_points, 20)
    if capped_kw > 0:
        score += capped_kw
        reasons.append(f"Matched {len(matched_kw)} profile keywords ({capped_kw:+d})")

    # Note SC clearance without claiming it is transferable
    if re.search(r"\b(sc\s+clearance|security\s+check|sc\s+cleared|eligible\s+for\s+sc)\b", text_low):
        reasons.append("Security clearance mentioned; check the candidate profile")

    # Note driving licence without car requirement neutrally
    if re.search(r"\bdriving\s+licen[cs]e\b", text_low):
        reasons.append("Driving licence mentioned (Alex holds a full UK driving licence)")

    # Missing JD keywords check (common requirements that are outside verified scope)
    missing_kw: list[str] = []
    never_claim_list = [str(x) for x in prof.get("never_claim", [])]
    for nc in never_claim_list:
        if len(nc) >= 3 and re.search(rf"\b{re.escape(nc.lower())}\b", text_low):
            missing_kw.append(nc)

    # 6. Red flags
    red_flags = _detect_red_flags(title, location, work_mode, description, liveness_status, prof)
    if sal_flag is not None and not any(rf.code == sal_flag.code for rf in red_flags):
        red_flags.append(sal_flag)

    rf_penalties = cfg.get("red_flag_penalties", {})
    hard_flags = [rf for rf in red_flags if rf.severity == "hard"]
    soft_flags = [rf for rf in red_flags if rf.severity == "soft"]

    for rf in hard_flags:
        score += int(rf_penalties.get("hard", -40))
        reasons.append(f"Hard red flag: {rf.label}")
    for rf in soft_flags:
        score += int(rf_penalties.get("soft", -12))
        reasons.append(f"Soft red flag: {rf.label}")

    # Hard caps for out-of-scope, non-UK, and closed jobs
    if oos_reason is not None:
        score = min(score, 35)
    if not is_uk_location(location, description=description):
        score = min(score, 25)
    if liveness_status == "closed":
        score = min(score, 25)

    final_score = max(0, min(100, int(round(score))))

    # 7. Recommendation
    thresholds = cfg.get("thresholds", {})
    strong_t = int(thresholds.get("strong_fit", 75))
    good_t = int(thresholds.get("good_fit", 60))
    review_t = int(thresholds.get("review", 45))

    if dedupe_status != "new" and not dedupe_override:
        recommendation = "Duplicate"
    elif hard_flags:
        recommendation = "Reject (red flag)"
    elif oos_reason is not None or final_score < review_t:
        recommendation = "Low fit"
    elif soft_flags:
        recommendation = "Review"
    elif final_score >= strong_t:
        recommendation = "Strong fit"
    elif final_score >= good_t:
        recommendation = "Good fit"
    else:
        recommendation = "Review"

    return ScoreResult(
        fit_score=final_score,
        recommendation=recommendation,
        role_family=role_family,
        reasons=[clean_generated_text(r) for r in reasons],
        red_flags=red_flags,
        matched_keywords=matched_kw,
        missing_keywords=missing_kw[:15],
    )


def should_use_gemini_scoring(settings: Settings | None = None, use_gemini: bool | None = None) -> bool:
    """Gemini scoring runs only when asked, or when GEMINI_AUTO_SCORE is on."""
    s = settings or get_settings()
    if not s.gemini_api_key:
        return False
    if use_gemini is None:
        return bool(getattr(s, "gemini_auto_score", False))
    return bool(use_gemini)


def _stored_gemini_payload(job: dict[str, Any]) -> dict[str, Any] | None:
    """Reuse a saved Gemini score when the job content has not changed."""
    raw = job.get("gemini_json")
    if not raw:
        return None
    stored_fp = str(job.get("score_fingerprint") or "").strip()
    if not stored_fp or stored_fp != job_score_fingerprint(job):
        return None
    if isinstance(raw, dict):
        payload = raw
    else:
        try:
            payload = json.loads(str(raw))
        except json.JSONDecodeError:
            return None
    if not isinstance(payload, dict):
        return None
    from app.engine.gemini import validate_gemini_score_payload

    return validate_gemini_score_payload(payload)


def score_job_with_gemini_fallback(
    conn: sqlite3.Connection,
    job: dict[str, Any],
    profile: dict[str, Any] | None = None,
    scoring: dict[str, Any] | None = None,
    settings: Settings | None = None,
    *,
    gemini_client: Any | None = None,
) -> tuple[ScoreResult, dict[str, Any] | None]:
    """Score a job with structured Gemini JSON if configured, falling back gracefully to deterministic scoring."""
    s = settings or get_settings()
    det = score_job_dict(job, profile=profile, scoring=scoring, settings=s)
    if not s.gemini_api_key:
        det.scoring_method = "deterministic"
        return (det, None)

    gem = _stored_gemini_payload(job)
    if gem is None:
        gem = score_job_with_gemini(conn, job, settings=s, client=gemini_client)
    if gem is None:
        det.scoring_method = "deterministic_fallback"
        return (det, None)

    dedupe_status = str(job.get("dedupe_status") or "new")
    dedupe_override = bool(job.get("dedupe_override"))
    verdict = str(gem["verdict"])
    if dedupe_status != "new" and not dedupe_override:
        verdict = "Duplicate"

    gem_flags = [
        RedFlag(
            code=str(rf["code"]),
            severity=str(rf["severity"]),
            label=str(rf["label"]),
            evidence=str(rf["evidence"]),
        )
        for rf in gem["red_flags"]
    ]
    merged_flags = list(gem_flags)
    seen_codes = {rf.code for rf in merged_flags}
    for det_flag in det.red_flags:
        if det_flag.severity == "hard" and det_flag.code not in seen_codes:
            merged_flags.append(det_flag)
            seen_codes.add(det_flag.code)

    fit_score = int(gem["fit_score"])
    if any(rf.code in ("closed_job", "non_uk") for rf in merged_flags):
        fit_score = min(fit_score, 25)
        if verdict != "Duplicate":
            verdict = "Reject (red flag)"

    result = ScoreResult(
        fit_score=fit_score,
        recommendation=verdict,
        role_family=det.role_family,
        reasons=list(gem["reasons"]),
        red_flags=merged_flags,
        matched_keywords=det.matched_keywords,
        missing_keywords=det.missing_keywords,
        scoring_method="gemini",
    )
    return (result, gem)


def job_score_fingerprint(job: dict[str, Any]) -> str:
    raw = "|".join(
        [
            str(job.get("title") or ""),
            str(job.get("company") or ""),
            str(job.get("location") or ""),
            str(job.get("work_mode") or ""),
            str(job.get("salary_raw") or ""),
            str(job.get("salary_min") or ""),
            str(job.get("salary_max") or ""),
            str(job.get("description") or ""),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _needs_fingerprint_backfill(job: dict[str, Any]) -> bool:
    """Existing scored jobs gained an empty fingerprint column and must not be rescored for that."""
    return (
        bool(str(job.get("scored_at") or "").strip()) and not str(job.get("score_fingerprint") or "").strip()
    )


def _needs_rescore(job: dict[str, Any]) -> bool:
    if not str(job.get("scored_at") or "").strip():
        return True
    stored = str(job.get("score_fingerprint") or "").strip()
    if not stored:
        return False
    return stored != job_score_fingerprint(job)


def _write_job_score(
    conn: sqlite3.Connection,
    job_id: int,
    job_dict: dict[str, Any],
    res: ScoreResult,
    gem_payload: dict[str, Any] | None,
    now: str,
) -> None:
    conn.execute(
        """
        UPDATE jobs
        SET fit_score = ?,
            recommendation = ?,
            role_family = ?,
            reasons_json = ?,
            red_flags_json = ?,
            matched_keywords_json = ?,
            missing_keywords_json = ?,
            gemini_json = COALESCE(?, gemini_json),
            scoring_method = ?,
            scored_at = ?,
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
            now,
            job_score_fingerprint(job_dict),
            job_id,
        ),
    )


def score_one_job(
    conn: sqlite3.Connection,
    job_id: int,
    settings: Settings | None = None,
    *,
    use_gemini: bool = False,
    gemini_client: Any | None = None,
) -> ScoreResult:
    """Score one saved job. Gemini runs only when use_gemini is true."""
    s = settings or get_settings()
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"Job {job_id} not found")
    job_dict = dict(row)
    prof = load_profile(s)
    cfg = load_scoring(s)
    gem_payload: dict[str, Any] | None = None
    if should_use_gemini_scoring(s, use_gemini=use_gemini):
        res, gem_payload = score_job_with_gemini_fallback(
            conn,
            job_dict,
            profile=prof,
            scoring=cfg,
            settings=s,
            gemini_client=gemini_client,
        )
    else:
        res = score_job_dict(job_dict, profile=prof, scoring=cfg, settings=s)
    _write_job_score(conn, job_id, job_dict, res, gem_payload, utc_now_iso())
    conn.commit()
    return res


def score_all_jobs(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    *,
    use_gemini: bool | None = None,
    gemini_client: Any | None = None,
) -> dict[str, int]:
    """Score new or changed jobs. Gemini is used only when asked or GEMINI_AUTO_SCORE is on."""
    s = settings or get_settings()
    prof = load_profile(s)
    cfg = load_scoring(s)
    rows = conn.execute("SELECT * FROM jobs").fetchall()
    want_gemini = should_use_gemini_scoring(s, use_gemini=use_gemini)
    now = utc_now_iso()
    counts: dict[str, int] = {
        "scored": 0,
        "skipped": 0,
        "Strong fit": 0,
        "Good fit": 0,
        "Review": 0,
        "Low fit": 0,
        "Reject (red flag)": 0,
        "Duplicate": 0,
        "scored_gemini": 0,
        "scored_deterministic": 0,
        "scored_fallback": 0,
    }

    for row in rows:
        job_dict = dict(row)
        if _needs_fingerprint_backfill(job_dict):
            conn.execute(
                "UPDATE jobs SET score_fingerprint = ? WHERE id = ?",
                (job_score_fingerprint(job_dict), row["id"]),
            )
            counts["skipped"] += 1
            rec = str(job_dict.get("recommendation") or "")
            if rec:
                counts[rec] = counts.get(rec, 0) + 1
            conn.commit()
            continue
        if not _needs_rescore(job_dict):
            counts["skipped"] += 1
            rec = str(job_dict.get("recommendation") or "")
            if rec:
                counts[rec] = counts.get(rec, 0) + 1
            continue
        gem_payload: dict[str, Any] | None = None
        if want_gemini:
            res, gem_payload = score_job_with_gemini_fallback(
                conn,
                job_dict,
                profile=prof,
                scoring=cfg,
                settings=s,
                gemini_client=gemini_client,
            )
        else:
            res = score_job_dict(job_dict, profile=prof, scoring=cfg, settings=s)

        _write_job_score(conn, int(row["id"]), job_dict, res, gem_payload, now)
        counts["scored"] += 1
        counts[res.recommendation] = counts.get(res.recommendation, 0) + 1
        if res.scoring_method == "gemini":
            counts["scored_gemini"] += 1
        elif res.scoring_method == "deterministic_fallback":
            counts["scored_fallback"] += 1
        else:
            counts["scored_deterministic"] += 1
        conn.commit()

    return counts
