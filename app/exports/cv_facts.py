"""Master CV facts used to tailor a Layout C CV without inventing experience."""

from __future__ import annotations

import re
from typing import Any

# Every tailored bullet, achievement and skill line must trace back to one of these facts.
MASTER_FACTS: dict[str, dict[str, str]] = {
    "ach_migration": {
        "kind": "achievement",
        "heading": "Finance System Access Migration:",
        "text": "Coordinated an access migration for 80 users at the fictional Severn "
        "Valley Logistics company, comparing the finance system, Active "
        "Directory and SailPoint IdentityIQ.",
    },
    "ach_extract": {
        "kind": "achievement",
        "heading": "Custom Governance Extract:",
        "text": "Created a weekly permissions report that showed managers which "
        "secondary permissions needed reviewing.",
    },
    "ach_importer": {
        "kind": "achievement",
        "heading": "Role-Based Access Importer:",
        "text": "Built a spreadsheet importer that converted approved job-role "
        "requests into access records, saving 20 minutes per batch.",
    },
    "ach_powershell": {
        "kind": "achievement",
        "heading": "PowerShell Automation:",
        "text": "Wrote PowerShell scripts to create starter accounts and update "
        "group membership when staff changed departments.",
    },
    "ach_merger": {
        "kind": "achievement",
        "heading": "Warehouse System Onboarding:",
        "text": "Set up directory groups and sign-in support for a new warehouse application.",
    },
    "ach_promotion": {
        "kind": "achievement",
        "heading": "Team Documentation:",
        "text": "Wrote starter and leaver checklists and trained two colleagues to use them.",
    },
    "skill_ad": {"kind": "skill", "text": "Active Directory and Windows Server"},
    "skill_entra": {"kind": "skill", "text": "Microsoft Entra ID (MFA, sign-in logs and security groups)"},
    "skill_ps": {"kind": "skill", "text": "PowerShell and SQL"},
    "skill_portfolio": {"kind": "skill", "text": "Personal projects in identity automation"},
    "skill_iiq": {"kind": "skill", "text": "SailPoint IdentityIQ access reviews"},
    "skill_pam": {"kind": "skill", "text": "Privileged access and service account administration"},
    "skill_snow": {"kind": "skill", "text": "ServiceNow access requests and incident management"},
    "skill_consoles": {"kind": "skill", "text": "Access administration for 25 business applications"},
    "skill_mfa": {"kind": "skill", "text": "Multi-factor authentication support"},
    "skill_auth_kw": {"kind": "skill", "text": "Access administration"},
    "skill_gov_kw": {"kind": "skill", "text": "Role-based access control and least privilege"},
    "skill_idn": {"kind": "skill", "text": "Identity lifecycle administration"},
    "skill_jml": {"kind": "skill", "text": "Joiner, mover and leaver processes and access reviews"},
    "skill_audit": {"kind": "skill", "text": "Audit evidence and remediation tracking"},
    "skill_office": {"kind": "skill", "text": "Excel and SharePoint"},
    "skill_delivery": {"kind": "skill", "text": "Technical writing and user training"},
    "exp_jml": {
        "kind": "experience",
        "role": "iam",
        "text": "Handled joiner, mover and leaver requests in ServiceNow, giving new "
        "starters access and removing access when staff left.",
    },
    "exp_entra_ad": {
        "kind": "experience",
        "role": "iam",
        "text": "Managed user accounts and security groups in Active Directory and "
        "Microsoft Entra ID, and helped users with multi-factor "
        "authentication.",
    },
    "exp_iiq": {
        "kind": "experience",
        "role": "iam",
        "text": "Prepared quarterly access review campaigns in SailPoint IdentityIQ and "
        "followed up with managers who had outstanding reviews.",
    },
    "exp_rbac": {
        "kind": "experience",
        "role": "iam",
        "text": "Worked with department managers to map job roles to standard access "
        "and remove permissions people no longer needed.",
    },
    "exp_pam": {
        "kind": "experience",
        "role": "iam",
        "text": "Managed privileged accounts and service accounts, checking that each "
        "account had a named owner.",
    },
    "exp_support": {
        "kind": "experience",
        "role": "iam",
        "text": "Investigated access problems with business applications and shared folders.",
    },
    "exp_audit": {
        "kind": "experience",
        "role": "iam",
        "text": "Collected audit evidence and wrote procedures for the identity team.",
    },
    "exp_ps": {
        "kind": "experience",
        "role": "iam",
        "text": "Automated routine account checks with PowerShell and SQL reports.",
    },
    "exp_access_admin": {
        "kind": "experience",
        "role": "access",
        "text": "Created and disabled user accounts in response to approved HR requests.",
    },
    "exp_access_move": {
        "kind": "experience",
        "role": "access",
        "text": "Kept a record of group membership changes and resolved access tickets for office staff.",
    },
    "exp_apprentice_growth": {
        "kind": "experience",
        "role": "apprentice",
        "text": "Supported staff with password resets and new starter "
        "equipment while completing an IT apprenticeship.",
    },
    "exp_apprentice_mfa": {
        "kind": "experience",
        "role": "apprentice",
        "text": "Helped colleagues register for multi-factor authentication "
        "and recorded unresolved issues for the senior team.",
    },
}

EXPERIENCE_ROLES: list[dict[str, str]] = [
    {"key": "iam", "title": "IAM Analyst", "dates": "March 2024 to November 2026"},
    {"key": "access", "title": "Access Administrator", "dates": "April 2023 to February 2024"},
    {"key": "apprentice", "title": "IT Support Apprentice", "dates": "April 2022 to March 2023"},
]

DEFAULT_ACHIEVEMENT_IDS = ["ach_migration", "ach_extract", "ach_importer", "ach_promotion"]
DEFAULT_SKILL_IDS = [
    "skill_iiq",
    "skill_entra",
    "skill_ad",
    "skill_snow",
    "skill_pam",
    "skill_jml",
    "skill_audit",
    "skill_mfa",
    "skill_ps",
    "skill_office",
    "skill_consoles",
    "skill_delivery",
]
DEFAULT_IAM_EXPERIENCE_IDS = ["exp_jml", "exp_iiq", "exp_rbac", "exp_audit", "exp_entra_ad", "exp_pam"]
GENERIC_OVERLAP_LIMIT = 0.70
IAM_BULLET_CAP = 6
CLEARANCE_SENTENCE = "Fictional candidate profile for demonstration"
UNSUPPORTED_CLAIMS = (
    "product and pricing data",
    "pricing evaluation",
    "python-adjacent scripting",
    "resolving technical vulnerabilities",
)

_STOP = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "across",
    "into",
    "over",
    "after",
    "using",
    "used",
    "were",
    "was",
    "are",
    "his",
    "her",
    "their",
    "a",
    "an",
    "to",
    "of",
    "in",
    "on",
    "by",
    "or",
    "as",
    "at",
}


def master_fact_catalogue_for_prompt() -> str:
    lines = []
    for fact_id, fact in MASTER_FACTS.items():
        heading = fact.get("heading")
        role = fact.get("role")
        prefix = f"{fact_id} [{fact['kind']}" + (f"/{role}" if role else "") + "]"
        body = f"{heading} {fact['text']}" if heading else fact["text"]
        lines.append(f"- {prefix}: {body}")
    return "\n".join(lines)


def _tokens(text: str) -> set[str]:
    return {tok for tok in re.findall(r"[a-z0-9+]{3,}", (text or "").lower()) if tok not in _STOP}


def bullet_traces_to_fact(bullet: str, fact_id: str) -> bool:
    fact = MASTER_FACTS.get(fact_id)
    if fact is None:
        return False
    source = f"{fact.get('heading', '')} {fact['text']}"
    bullet_tokens = _tokens(bullet)
    fact_tokens = _tokens(source)
    if not bullet_tokens or not fact_tokens:
        return False
    overlap = bullet_tokens & fact_tokens
    return (len(overlap) / len(bullet_tokens) >= 0.45) or len(overlap) >= 4


def normalise_number_token(value: str) -> str:
    """Treat 1500+, 1,500+ and 30% / 30 percent as the same figure."""
    text = (value or "").lower().replace(",", "").replace(" ", "")
    text = text.replace("percent", "%")
    text = text.rstrip("+")
    text = text.rstrip("%")
    return text


def _number_tokens(text: str) -> list[str]:
    return re.findall(
        r"\d[\d,]*(?:\.\d+)?\+?%?|\d[\d,]*(?:\.\d+)?\s*percent", text or "", flags=re.IGNORECASE
    )


def invented_numbers(bullet: str, fact_id: str) -> list[str]:
    fact = MASTER_FACTS.get(fact_id) or {}
    source = f"{fact.get('heading', '')} {fact.get('text', '')}"
    allowed = {normalise_number_token(num) for num in _number_tokens(source)}
    invented: list[str] = []
    for num in _number_tokens(bullet or ""):
        if normalise_number_token(num) not in allowed:
            invented.append(num)
    return invented


KEYWORD_ONLY_TERMS = ("passwordless", "fido2")

# Hands-on wording may attach only to these verified operational skills.
HANDS_ON_SKILLS = (
    "sailpoint identityiq",
    "active directory",
    "windows server",
    "osirium",
    "servicenow",
    "powershell",
    "microsoft entra id",
    "entra id",
    "mfa",
    "jml",
    "rbac",
)

SUPPORT_ONLY_SKILLS = ("conditional access",)


def skill_heading_for(fact_id: str, text: str = "") -> str:
    """Place a skill under the heading that matches the master profile."""
    groups = {
        "skill_entra": "Identity Platforms and Directories",
        "skill_ad": "Identity Platforms and Directories",
        "skill_iiq": "Identity Platforms and Directories",
        "skill_idn": "Identity Platforms and Directories",
        "skill_portfolio": "Identity Platforms and Directories",
        "skill_jml": "Governance, IGA and Assurance",
        "skill_audit": "Governance, IGA and Assurance",
        "skill_gov_kw": "Governance, IGA and Assurance",
        "skill_mfa": "Authentication and Privileged Access",
        "skill_pam": "Authentication and Privileged Access",
        "skill_auth_kw": "Authentication and Privileged Access",
        "skill_snow": "Service Management, Tooling and Delivery",
        "skill_ps": "Service Management, Tooling and Delivery",
        "skill_office": "Service Management, Tooling and Delivery",
        "skill_delivery": "Service Management, Tooling and Delivery",
        "skill_consoles": "Service Management, Tooling and Delivery",
    }
    if fact_id in groups:
        return groups[fact_id]
    low = (text or "").lower()
    if any(token in low for token in ("entra", "active directory", "identityiq", "identitynow")):
        return "Identity Platforms and Directories"
    if any(token in low for token in ("jml", "audit", "rbac", "governance", "grc")):
        return "Governance, IGA and Assurance"
    if any(token in low for token in ("mfa", "conditional access", "pam", "privileged")):
        return "Authentication and Privileged Access"
    return "Service Management, Tooling and Delivery"


def achievement_heading(heading: str) -> str:
    text = (heading or "").strip()
    if text and not text.endswith(":"):
        return text + ":"
    return text


def public_skill_text(text: str) -> str:
    """Drop internal catalogue labels so they never print on the CV."""
    cleaned = re.sub(
        r"^(Authentication|Governance)\s+keywords:\s*",
        "",
        (text or "").strip(),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s*\((?:keyword familiarity|keywords?)\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bkeywords?:\s*", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip() or (text or "").strip()


def repair_skill_line(text: str) -> str:
    """Drop keyword-only skill claims. Prefer leaving them off the CV entirely."""
    cleaned = public_skill_text(text)
    low = cleaned.lower()
    if "awareness" in low and any(term in low for term in KEYWORD_ONLY_TERMS):
        return ""
    for term in sorted(KEYWORD_ONLY_TERMS, key=len, reverse=True):
        cleaned = re.sub(rf"\b{re.escape(term)}\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"\s*,\s*,+", ", ", cleaned)
    cleaned = re.sub(r"^(?:and|,)\s*", "", cleaned.strip(" ,;"))
    cleaned = re.sub(r"\s+(?:and|,)\s*$", "", cleaned)
    cleaned = cleaned.strip(" ,;")
    if not cleaned or cleaned.lower() in {"and", "or"}:
        return ""
    return cleaned


def repair_skill_claims(text: str) -> str:
    """Strip or downgrade expertise claims that the master profile does not support."""
    sentences = re.split(r"(?<=[.!?])\s+", text or "")
    kept: list[str] = []
    for sentence in sentences:
        if not sentence.strip():
            continue
        low = sentence.lower()
        restricted = (
            any(term in low for term in KEYWORD_ONLY_TERMS) or "privileged identity management" in low
        )
        hands = bool(re.search(r"\b(hands-on|expertise|expert)\b", low))
        support_only = any(term in low for term in SUPPORT_ONLY_SKILLS)
        if restricted and "awareness" not in low:
            sentence = repair_skill_line(sentence)
            low = sentence.lower()
            hands = bool(re.search(r"\b(hands-on|expertise|expert)\b", low))
            support_only = any(term in low for term in SUPPORT_ONLY_SKILLS)
        if hands and support_only:
            sentence = re.sub(
                r"\bhands-on expertise in\b", "operational support for", sentence, flags=re.IGNORECASE
            )
            sentence = re.sub(r"\bhands-on\b", "operational", sentence, flags=re.IGNORECASE)
            sentence = re.sub(r"\bexpertise\b", "operational support", sentence, flags=re.IGNORECASE)
        if (
            "conditional access" in sentence.lower()
            and "conditional access operational support" not in sentence.lower()
        ):
            sentence = re.sub(
                r"conditional access",
                "Conditional Access operational support",
                sentence,
                flags=re.IGNORECASE,
            )
        if "microsoft entra id administration" in sentence.lower():
            sentence = re.sub(
                r"Microsoft Entra ID administration",
                "Microsoft Entra ID operational support",
                sentence,
                flags=re.IGNORECASE,
            )
        sentence = repair_skill_line(sentence) if sentence else ""
        if sentence.strip():
            kept.append(sentence.strip())
    return " ".join(kept)


def fact_ids_of_kind(kind: str) -> list[str]:
    return [fact_id for fact_id, fact in MASTER_FACTS.items() if fact["kind"] == kind]


def experience_ids_for_role(role: str) -> list[str]:
    return [
        fact_id
        for fact_id, fact in MASTER_FACTS.items()
        if fact["kind"] == "experience" and fact.get("role") == role
    ]


def selection_overlap_ratio(selected_ids: list[str], default_ids: list[str]) -> float:
    selected = [item for item in selected_ids if item]
    default = [item for item in default_ids if item]
    if not selected or not default:
        return 0.0
    selected_set = set(selected)
    default_set = set(default)
    set_overlap = len(selected_set & default_set) / max(len(selected_set), len(default_set))
    order_hits = sum(1 for left, right in zip(selected, default, strict=False) if left == right)
    order_overlap = order_hits / max(len(selected), len(default))
    return max(set_overlap, order_overlap)


def master_profile_corpus() -> str:
    parts = ["Severn Valley Logistics", "Riverdale", "Alex Morgan", "fictional"]
    for fact in MASTER_FACTS.values():
        parts.append(str(fact.get("heading") or ""))
        parts.append(str(fact.get("text") or ""))
    for role in EXPERIENCE_ROLES:
        parts.extend(str(value) for value in role.values())
    parts.extend(
        [
            "Active Directory",
            "Microsoft Entra ID",
            "SailPoint IdentityIQ",
            "ServiceNow",
            "Excel",
            "SharePoint",
            "25 business applications",
        ]
    )
    return " ".join(parts).lower()


_DRAFT_WORDS = {
    "analyst",
    "applying",
    "contract",
    "ended",
    "experience",
    "includes",
    "october",
    "tailored",
    "transferred",
    "verified",
    "consultant",
    "specialist",
    "professional",
    "profile",
    "summary",
    "suitability",
    "review",
    "draft",
    "handled",
    "managed",
    "supported",
    "delivered",
    "worked",
    "including",
    "across",
    "within",
    "extensive",
    "proven",
    "streamlined",
}


_FACTUAL_CLAIM_MARKERS = (
    "okta",
    "cissp",
    "cism",
    "crisc",
    "sailpoint certified",
    "iso 27001",
    "soc 2",
    "python",
    "pricing",
    "vulnerabilit",
)


def unsupported_claims(text: str, allowed_text: str = "") -> list[str]:
    """Flag factual claims that are not in the master profile. Ordinary words are ignored."""
    low = (text or "").lower()
    corpus = master_profile_corpus()
    found: list[str] = []
    for phrase in UNSUPPORTED_CLAIMS:
        if phrase in low and phrase not in corpus:
            found.append(phrase)
    for marker in _FACTUAL_CLAIM_MARKERS:
        if marker in low and marker not in corpus and marker not in (allowed_text or "").lower():
            found.append(marker)
    for number in re.findall(r"\d[\d,]*(?:\.\d+)?\+?%?", text or ""):
        token = normalise_number_token(number)
        if re.fullmatch(r"(?:19|20)\d{2}", token):
            continue
        known = {normalise_number_token(item) for item in re.findall(r"\d[\d,]*(?:\.\d+)?\+?%?", corpus)}
        if token and token not in known and token not in re.sub(r"\D", "", allowed_text or ""):
            found.append(number)
    found.extend(mismatched_awards(text))
    return found


def mismatched_awards(text: str) -> list[str]:
    problems: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if "recognition award" in sentence.lower():
            problems.append("The fictional profile does not include a recognition award")
    return problems


def selection_is_generic(
    achievement_ids: list[str],
    skill_ids: list[str],
    experience_ids: list[str] | None = None,
) -> bool:
    ach_overlap = selection_overlap_ratio(achievement_ids, DEFAULT_ACHIEVEMENT_IDS)
    skill_overlap = selection_overlap_ratio(skill_ids, DEFAULT_SKILL_IDS)
    iam_pool = experience_ids_for_role("iam")
    iam_ids = [item for item in (experience_ids or []) if item in iam_pool]
    exp_overlap = selection_overlap_ratio(iam_ids, DEFAULT_IAM_EXPERIENCE_IDS) if iam_ids else 0.0
    full_pool = bool(iam_ids) and set(iam_ids) == set(iam_pool)
    return (
        ach_overlap > GENERIC_OVERLAP_LIMIT
        or skill_overlap > GENERIC_OVERLAP_LIMIT
        or exp_overlap > GENERIC_OVERLAP_LIMIT
        or full_pool
    )


def skills_prioritised_for_advert(job_text: str, limit: int = 12) -> list[str]:
    hay = (job_text or "").lower()
    scored: list[tuple[int, str]] = []
    for fact_id, fact in MASTER_FACTS.items():
        if fact["kind"] != "skill":
            continue
        tokens = _tokens(fact["text"])
        score = sum(1 for tok in tokens if tok in hay)
        scored.append((score, fact_id))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [fact_id for _score, fact_id in scored[:limit]]


def default_skill_groups(
    items: list[str],
    fact_ids: list[str] | None = None,
) -> list[tuple[str, list[str]]]:
    labels = [
        "Identity Platforms and Directories",
        "Governance, IGA and Assurance",
        "Authentication and Privileged Access",
        "Service Management, Tooling and Delivery",
    ]
    buckets: dict[str, list[str]] = {label: [] for label in labels}
    for idx, item in enumerate(items):
        fact_id = fact_ids[idx] if fact_ids and idx < len(fact_ids) else ""
        buckets[skill_heading_for(fact_id, item)].append(item)
    groups = [(label, buckets[label]) for label in labels if buckets[label]]
    return groups or [("Key Skills", items)]


def _advert_score(fact_id: str, advert: str) -> int:
    fact = MASTER_FACTS.get(fact_id) or {}
    hay = (advert or "").lower()
    return sum(1 for tok in _tokens(f"{fact.get('heading', '')} {fact.get('text', '')}") if tok in hay)


def repair_experience_selection(
    experience: dict[str, list[str]],
    experience_ids: list[str],
    advert: str,
) -> tuple[dict[str, list[str]], list[str]]:
    """Trim a full IAM pool to 6 advert-relevant bullets and top up short earlier roles."""
    iam_pairs = [
        (fact_id, text)
        for fact_id, text in zip(
            experience_ids, _experience_texts_in_id_order(experience, experience_ids), strict=False
        )
        if (MASTER_FACTS.get(fact_id) or {}).get("role") == "iam"
    ]
    if len(iam_pairs) > IAM_BULLET_CAP:
        iam_pairs = sorted(iam_pairs, key=lambda item: (-_advert_score(item[0], advert), item[0]))[
            :IAM_BULLET_CAP
        ]
    kept_ids = [fact_id for fact_id, _text in iam_pairs]
    kept_iam = [text for _fact_id, text in iam_pairs]
    for role_key in ("access", "apprentice"):
        current_ids = [
            fact_id for fact_id in experience_ids if (MASTER_FACTS.get(fact_id) or {}).get("role") == role_key
        ]
        if len(current_ids) >= 2:
            kept_ids.extend(current_ids)
            continue
        ranked = sorted(
            experience_ids_for_role(role_key),
            key=lambda fact_id: (-_advert_score(fact_id, advert), fact_id),
        )
        for fact_id in ranked:
            if fact_id not in current_ids:
                current_ids.append(fact_id)
            if len(current_ids) >= 2:
                break
        kept_ids.extend(current_ids)
        experience[role_key] = [MASTER_FACTS[fact_id]["text"] for fact_id in current_ids]
    experience["iam"] = kept_iam or experience.get("iam") or []
    # Keep non-IAM bullets that were already accepted, then the topped-up roles.
    ordered_ids: list[str] = []
    for fact_id in kept_ids:
        if fact_id not in ordered_ids:
            ordered_ids.append(fact_id)
    experience["access"] = (
        [
            text
            for fact_id, text in zip(
                experience_ids, _experience_texts_in_id_order(experience, experience_ids), strict=False
            )
            if (MASTER_FACTS.get(fact_id) or {}).get("role") == "access"
        ]
        or experience.get("access")
        or []
    )
    if len(experience["access"]) < 2:
        experience["access"] = [
            MASTER_FACTS[fact_id]["text"]
            for fact_id in ordered_ids
            if (MASTER_FACTS.get(fact_id) or {}).get("role") == "access"
        ]
    experience["apprentice"] = (
        [
            MASTER_FACTS[fact_id]["text"]
            for fact_id in ordered_ids
            if (MASTER_FACTS.get(fact_id) or {}).get("role") == "apprentice"
        ]
        or experience.get("apprentice")
        or []
    )
    return experience, ordered_ids


def _experience_texts_in_id_order(experience: dict[str, list[str]], experience_ids: list[str]) -> list[str]:
    buckets = {role: list(texts) for role, texts in experience.items()}
    texts: list[str] = []
    for fact_id in experience_ids:
        role = str((MASTER_FACTS.get(fact_id) or {}).get("role") or "iam")
        if buckets.get(role):
            texts.append(buckets[role].pop(0))
        else:
            texts.append(str((MASTER_FACTS.get(fact_id) or {}).get("text") or ""))
    return texts


def resolve_tailored_sections(
    payload: dict[str, Any], advert: str = ""
) -> tuple[dict[str, Any] | None, list[str]]:
    """Turn Gemini fact selections into CV sections, or return the tracing failures."""
    flagged: list[str] = []

    achievements: list[tuple[str, str]] = []
    for item in payload.get("achievements") or []:
        if not isinstance(item, dict):
            flagged.append("Achievement entry was not an object.")
            continue
        fact_id = str(item.get("fact_id") or "").strip()
        heading = achievement_heading(
            str(item.get("heading") or (MASTER_FACTS.get(fact_id) or {}).get("heading") or "").strip()
        )
        body = str(item.get("body") or item.get("text") or "").strip()
        if not fact_id or fact_id not in MASTER_FACTS or MASTER_FACTS[fact_id]["kind"] != "achievement":
            flagged.append(f"Achievement does not trace to a master-profile fact: '{body or fact_id}'")
            continue
        if not bullet_traces_to_fact(f"{heading} {body}", fact_id):
            flagged.append(f"Achievement wording does not trace to master fact {fact_id}.")
            continue
        extra_nums = invented_numbers(f"{heading} {body}", fact_id)
        if extra_nums:
            flagged.append(
                f"Achievement {fact_id} added figures that are not in the master profile: {', '.join(extra_nums)}"
            )
            continue
        achievements.append((heading, body))

    skill_lines: list[str] = []
    skill_fact_ids_kept: list[str] = []
    for item in payload.get("skills") or []:
        if isinstance(item, dict):
            fact_id = str(item.get("fact_id") or "").strip()
            text = str(item.get("text") or "").strip()
        else:
            fact_id = ""
            text = str(item).strip()
        if not fact_id or fact_id not in MASTER_FACTS or MASTER_FACTS[fact_id]["kind"] != "skill":
            flagged.append(f"Skill line does not trace to a master-profile fact: '{text or fact_id}'")
            continue
        public_text = public_skill_text(text)
        if not bullet_traces_to_fact(public_text, fact_id) and not bullet_traces_to_fact(text, fact_id):
            flagged.append(f"Skill wording does not trace to master fact {fact_id}.")
            continue
        cleaned_skill = repair_skill_line(public_skill_text(MASTER_FACTS[fact_id]["text"]))
        if cleaned_skill:
            skill_lines.append(cleaned_skill)
            skill_fact_ids_kept.append(fact_id)

    experience: dict[str, list[str]] = {"iam": [], "access": [], "apprentice": []}
    experience_ids: list[str] = []
    for item in payload.get("experience_bullets") or []:
        if not isinstance(item, dict):
            flagged.append("Experience bullet was not an object.")
            continue
        fact_id = str(item.get("fact_id") or "").strip()
        text = str(item.get("text") or "").strip()
        fact = MASTER_FACTS.get(fact_id)
        if fact is None or fact["kind"] != "experience":
            flagged.append(f"Experience bullet does not trace to a master-profile fact: '{text or fact_id}'")
            continue
        if not bullet_traces_to_fact(text, fact_id):
            flagged.append(f"Experience wording does not trace to master fact {fact_id}.")
            continue
        extra_nums = invented_numbers(text, fact_id)
        if extra_nums:
            flagged.append(
                f"Experience bullet {fact_id} added figures that are not in the master profile: {', '.join(extra_nums)}"
            )
            continue
        role = fact.get("role") or "iam"
        experience.setdefault(role, []).append(text)
        experience_ids.append(fact_id)

    # Roles and dates are fixed in code. If Gemini omitted a role, keep the master-profile bullets.
    for role_key in ("iam", "access", "apprentice"):
        if experience.get(role_key):
            continue
        for fact_id in experience_ids_for_role(role_key)[:2]:
            experience.setdefault(role_key, []).append(MASTER_FACTS[fact_id]["text"])
            experience_ids.append(fact_id)

    experience, experience_ids = repair_experience_selection(experience, experience_ids, advert)

    if len(achievements) < 3:
        flagged.append("Tailored CV needs at least 3 achievements traced to the master profile.")
    if len(skill_lines) < 8:
        for fact_id, fact in MASTER_FACTS.items():
            if fact["kind"] != "skill" or fact_id in skill_fact_ids_kept:
                continue
            cleaned_skill = repair_skill_line(public_skill_text(fact["text"]))
            if not cleaned_skill:
                continue
            skill_lines.append(cleaned_skill)
            skill_fact_ids_kept.append(fact_id)
            if len(skill_lines) >= 8:
                break
    if len(skill_lines) < 8:
        flagged.append("Tailored CV needs at least 8 skill lines traced to the master profile.")
    if len(experience["iam"]) < 4:
        flagged.append("Tailored CV needs at least 4 IAM experience bullets traced to the master profile.")
    if len(experience["access"]) < 2 or len(experience["apprentice"]) < 2:
        flagged.append(
            "Tailored CV must keep at least 2 access administration and 2 apprentice bullets from the master profile."
        )

    if flagged:
        return None, flagged
    achievement_ids = [
        str(item.get("fact_id")) for item in payload.get("achievements") or [] if isinstance(item, dict)
    ]
    skill_ids = [
        str(item.get("fact_id"))
        for item in payload.get("skills") or []
        if isinstance(item, dict) and item.get("fact_id")
    ]
    justifications = []
    for item in list(payload.get("achievements") or []) + list(payload.get("skills") or []):
        if isinstance(item, dict) and item.get("fact_id"):
            justifications.append(
                {
                    "fact_id": str(item.get("fact_id")),
                    "justification": str(item.get("justification") or "").strip(),
                }
            )
    return {
        "achievements": achievements,
        "skill_groups": default_skill_groups(skill_lines, skill_fact_ids_kept),
        "skill_lines": skill_lines,
        "iam_bullets": experience["iam"],
        "access_bullets": experience["access"],
        "apprentice_bullets": experience["apprentice"],
        "experience_fact_ids": experience_ids,
        "achievement_fact_ids": achievement_ids,
        "skill_fact_ids": skill_fact_ids_kept,
        "selection_justifications": justifications,
        "generic_selection": selection_is_generic(achievement_ids, skill_ids, experience_ids),
    }, []
