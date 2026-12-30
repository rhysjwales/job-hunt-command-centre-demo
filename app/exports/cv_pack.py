"""Tailored Application Pack generator (Layout C CV HTML/PDF, ATS gap report, suitability draft, interview prep)."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from app.config import Settings, get_settings, load_profile
from app.db import utc_now_iso
from app.engine.advert import ensure_full_job_description
from app.engine.cv_guard import (
    DEMO_PROJECT_REQUIRED,
    is_generic_cv_filename,
    job_tailored_cv,
    mark_job_cv_needed,
    mark_job_cv_ready,
)
from app.engine.gemini import draft_cv_with_model_fallback
from app.engine.normalize import classify_role_family, clean_generated_text
from app.exports.cv_facts import (
    CLEARANCE_SENTENCE,
    KEYWORD_ONLY_TERMS,
    SUPPORT_ONLY_SKILLS,
    achievement_heading,
    mismatched_awards,
    public_skill_text,
    repair_skill_claims,
    repair_skill_line,
    resolve_tailored_sections,
    unsupported_claims,
)
from app.exports.pdf import count_pdf_pages, render_html_to_pdf

SUBTITLE_BY_FAMILY: dict[str, str] = {
    "iam_governance": "IAM Analyst / IAM Consultant (Identity Governance)",
    "access_admin": "Access Administration Analyst / Identity Operations Specialist",
    "business_systems_analyst": "Business and Systems Analyst (IAM and Enterprise Applications)",
    "app_support_2nd_line": "2nd Line Application and Access Support Analyst",
    "cyber_ai_governance": "Cyber Security and AI Governance Analyst (IAM and Audit Assurance)",
    "project_support": "IT Project Support and Identity Delivery Analyst",
    "iam_engineer_bridge": "IAM Implementation Analyst / Technical Identity Specialist",
    "general_it": "IT Systems and Access Support Analyst",
    "other": "IAM Analyst / Systems and Access Governance Specialist",
}

JD_TRACKED_TERMS: list[str] = [
    "SailPoint IdentityIQ",
    "SailPoint IdentityNow",
    "Microsoft Entra ID",
    "Active Directory",
    "Conditional Access",
    "MFA",
    "Osirium PAM",
    "PAM",
    "RBAC",
    "JML",
    "ServiceNow ITSM",
    "PowerShell",
    "SQL",
    "Excel",
    "Power BI",
    "Windows Server",
    "Varonis",
    "Quest",
    "Access Reviews",
    "Audit Evidence",
    "Stakeholder Workshops",
    "Application Onboarding",
    "Decommissioning",
    "SOPs",
    "Confluence",
    "SharePoint",
    "2nd Line Support",
    "ITIL",
    "Agile",
    "SC Clearance",
    "Non-Human Identities",
    "Okta",
    "SAML",
    "OIDC",
    "SCIM",
    "ISO 27001",
    "SOC 2",
    "CISSP",
    "CISM",
    "CRISC",
    "BeanShell",
    "Intune",
    "Exchange Online",
    "Google Workspace",
    "PCI-DSS",
    "NIST",
]


@dataclass
class AccuracyCheckResult:
    passed: bool
    flagged_phrases: list[str]


def run_accuracy_check(
    cv_body_without_skills: str,
    full_text: str,
    profile: dict[str, Any],
    allowed_text: str = "",
    check_unsupported_claims: bool = False,
) -> AccuracyCheckResult:
    """Verify generated drafts against Alex's strict never-claim and keyword-only rules."""
    flagged: list[str] = []
    full_low = full_text.lower()

    for phrase in profile.get("never_claim", []):
        p = str(phrase).strip()
        if not p:
            continue
        if re.search(rf"\b{re.escape(p.lower())}\b", full_low):
            flagged.append(f"Never-claim phrase detected: '{p}'")

    # Keyword-only and never-claim items must not appear as skills or expertise.
    # Awareness wording is allowed, but the repair prefers to leave the item off.
    for kw in list(profile.get("keyword_only_skills", [])) + list(KEYWORD_ONLY_TERMS):
        k = str(kw).strip()
        if not k:
            continue
        if re.search(rf"\b{re.escape(k.lower())}\b", full_low) and "awareness" not in full_low:
            flagged.append(f"Keyword-only or restricted skill listed without awareness wording: '{k}'")
    for sentence in re.split(r"(?<=[.!?])\s+", full_text):
        low = sentence.lower()
        if re.search(r"\b(hands-on|expertise|expert)\b", low) and any(
            term in low for term in SUPPORT_ONLY_SKILLS + KEYWORD_ONLY_TERMS
        ):
            flagged.append(
                "Hands-on or expertise wording is attached to a skill that is not marked hands-on."
            )
        if "conditional access" in low and "conditional access operational support" not in low:
            flagged.append("Conditional Access must stay operational support only.")
        if "entra id administration" in low or "privileged identity management" in low:
            flagged.append(
                "Profile claims Entra administration or privileged identity management beyond the master profile."
            )

    if "\u2014" in full_text or "\u2013" in full_text:
        flagged.append("Disallowed em/en dash (U+2014 or U+2013) found in output.")

    extra_never = (
        "change management queues",
        "request and change queues",
        "change and iteration requests",
        "1st and 2nd line support",
        "1st line support",
        "owning change",
    )
    for phrase in extra_never:
        if phrase in full_low:
            flagged.append(f"Never-claim phrase detected: '{phrase}'")

    if "keyword familiarity" in full_low or re.search(r"\bkeywords?:", full_low):
        flagged.append("Internal skill qualifier or keywords label found in the draft.")

    if check_unsupported_claims:
        for claim in unsupported_claims(cv_body_without_skills, allowed_text=allowed_text):
            flagged.append(f"Unsupported claim not in the master profile: '{claim}'")
    for problem in mismatched_awards(f"{cv_body_without_skills}\n{full_text}"):
        flagged.append(problem)

    return AccuracyCheckResult(passed=len(flagged) == 0, flagged_phrases=flagged)


def neutralize_puffery(text: str) -> str:
    """Remove unsupported puffery without failing the draft."""
    cleaned = re.sub(r"\bextensive\s+", "", text or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"\bproven\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bstreamlined\b", "improved", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(extensive|proven)\b", "", cleaned, flags=re.IGNORECASE)
    return clean_generated_text(re.sub(r"\s{2,}", " ", cleaned))


def drop_offending_sentences(text: str, profile: dict[str, Any]) -> str:
    """Remove sentences that fail the accuracy check, keeping the rest of the draft."""
    parts = re.split(r"(?<=[.!?])\s+", text or "")
    kept: list[str] = []
    for part in parts:
        if not part.strip():
            continue
        check = run_accuracy_check(part, part, profile, check_unsupported_claims=True)
        if check.passed:
            kept.append(part.strip())
    return clean_generated_text(" ".join(kept))


def headline_for_job(job: dict[str, Any], subtitle: str) -> str:
    """Keep the CV headline on the target role when the advert is not an IAM job."""
    title = clean_generated_text(str(job.get("title") or "this role"))
    hay = f"{job.get('title', '')}\n{job.get('description', '')}".lower()
    current = clean_generated_text(subtitle or "")
    other_domain = bool(
        re.search(
            r"\b(ai safety|ai security|model security|ai governance|cyber security|security governance)\b",
            hay,
        )
    )
    generic_iam = bool(re.search(r"\biam specialist\b", current, flags=re.IGNORECASE))
    if other_domain and (generic_iam or title.lower() not in current.lower()):
        return clean_generated_text(
            f"{title} | transferable identity, access, audit and governance experience"
        )
    return current


def _never_claim_terms(profile: dict[str, Any]) -> list[str]:
    return [str(x).strip().lower() for x in profile.get("never_claim", []) if str(x).strip()]


def jd_focus_terms(job: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    hay = f"{job.get('title', '')}\n{job.get('description', '')}".lower()
    never = _never_claim_terms(profile)
    found: list[str] = []
    for term in JD_TRACKED_TERMS:
        tl = term.lower()
        if any(tl in nc or nc in tl for nc in never if len(nc) >= 3):
            continue
        if re.search(rf"\b{re.escape(tl)}\b", hay):
            found.append(term)
    return found


def pack_uses_job_description(job: dict[str, Any], cv_text: str, profile: dict[str, Any]) -> tuple[bool, str]:
    """A pack counts as tailored only when it uses this role's title, employer or description."""
    title = str(job.get("title") or "").strip()
    company = str(job.get("company") or "").strip()
    description = str(job.get("description") or "").strip()
    if not description:
        return False, "No job description is saved, so the CV cannot be tailored to this role."
    hay = (cv_text or "").lower()
    used_role = bool(title) and title.lower() in hay
    used_company = bool(company) and company.lower() in hay
    terms = jd_focus_terms(job, profile)
    used_terms = [term for term in terms if term.lower() in hay]
    if used_role or used_company or used_terms:
        return True, ""
    return False, "The CV text does not use this role's title, employer or description."


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "role").lower()).strip("-")
    return s[:48] or "role"


def _tailor_profile_to_job(base: str, job: dict[str, Any], profile: dict[str, Any]) -> str:
    title = clean_generated_text(str(job.get("title") or "this role"))
    company = clean_generated_text(str(job.get("company") or "this employer"))
    terms = jd_focus_terms(job, profile)[:6]
    extra = f" This CV is tailored for the {title} role at {company}."
    if terms:
        extra += " The advert asks for " + ", ".join(terms) + ", drawn from verified experience where listed."
    return clean_generated_text(base.rstrip() + extra)


def _build_profile_paragraph(role_family: str, technical_emphasis: bool) -> str:
    return clean_generated_text(
        "IAM Analyst with experience managing joiner, mover and leaver processes, Active Directory, Microsoft Entra ID and SailPoint IdentityIQ at a fictional logistics company. Supports access reviews, writes PowerShell and SQL checks, and keeps clear records for audits."
    )


def _select_achievements(role_family: str, technical_emphasis: bool) -> list[tuple[str, str]]:
    all_items: dict[str, tuple[str, str]] = {
        "migration": (
            "Finance System Access Migration:",
            "Coordinated an access migration for 80 users at the fictional Severn Valley "
            "Logistics company, comparing the finance system, Active Directory and SailPoint "
            "IdentityIQ.",
        ),
        "extract": (
            "Custom Governance Extract:",
            "Created a weekly permissions report that showed managers which secondary "
            "permissions needed reviewing.",
        ),
        "importer": (
            "Role-Based Access Importer:",
            "Built a spreadsheet importer that converted approved job-role requests into "
            "access records, saving 20 minutes per batch.",
        ),
        "powershell": (
            "PowerShell Automation:",
            "Wrote PowerShell scripts to create starter accounts and update group "
            "membership when staff changed departments.",
        ),
        "onboarding": (
            "Warehouse System Onboarding:",
            "Set up directory groups and sign-in support for a new warehouse application.",
        ),
        "documentation": (
            "Team Documentation:",
            "Wrote starter and leaver checklists and trained two colleagues to use them.",
        ),
    }
    if technical_emphasis:
        keys = ["powershell", "extract", "importer", "onboarding"]
    elif role_family == "business_systems_analyst":
        keys = ["migration", "importer", "extract", "documentation"]
    elif role_family == "cyber_ai_governance":
        keys = ["extract", "migration", "onboarding", "documentation"]
    else:
        keys = ["migration", "extract", "importer", "documentation"]
    return [all_items[k] for k in keys]


def _select_skill_groups(technical_emphasis: bool) -> list[tuple[str, list[str]]]:
    return [
        (
            "Directories and Identity Platforms",
            [
                "Active Directory and Windows Server",
                "Microsoft Entra ID (MFA, sign-in logs and security groups)",
                "SailPoint IdentityIQ access reviews",
                "Multi-factor authentication support",
            ],
        ),
        (
            "Access Governance",
            [
                "Joiner, mover and leaver processes and access reviews",
                "Role-based access control and least privilege",
                "Audit evidence and remediation tracking",
                "Privileged access and service account administration",
            ],
        ),
        (
            "Tools and Support",
            [
                "PowerShell and SQL",
                "ServiceNow access requests and incident management",
                "Excel and SharePoint",
                "Technical writing and user training",
                "Access administration for 25 business applications",
            ],
        ),
    ]


def _render_layout_c_cv_html(
    job: dict[str, Any],
    profile: dict[str, Any],
    subtitle: str,
    profile_text: str,
    achievements: list[tuple[str, str]],
    skill_groups: list[tuple[str, list[str]]],
    technical_emphasis: bool,
    include_draft_watermark: bool = False,
    iam_bullets: list[str] | None = None,
    access_bullets: list[str] | None = None,
    apprentice_bullets: list[str] | None = None,
) -> tuple[str, str]:
    """Render strictly 2-page A4 Layout C HTML CV and also return body text without Key Skills for accuracy checking.

    By default (include_draft_watermark=False) the CV HTML/PDF itself is clean and sendable
    without any 'DRAFT' badge or footer text. Draft labels remain in the UI, filenames, and companion files.
    """
    cand = profile.get("candidate", {})
    name = html.escape(str(cand.get("name", "Alex Morgan")).upper())
    location = html.escape(str(cand.get("location", "Riverdale, South Wales")))
    phone = html.escape(str(cand.get("phone", "07700 900123")))
    email_addr = str(cand.get("email", "alex.morgan@example.com"))
    website = str(cand.get("website", "https://alex-morgan.example"))
    linkedin = str(cand.get("linkedin", "https://alex-morgan.example/profile"))
    linkedin_disp = str(cand.get("linkedin_display", "alex-morgan.example/profile"))
    github = str(cand.get("github", "https://alex-morgan.example/code"))
    github_disp = str(cand.get("github_display", "alex-morgan.example/code"))
    clearance_line = clean_generated_text(
        f"Right to work in the UK | {CLEARANCE_SENTENCE} | Available Immediately"
    )

    ach_html = "\n".join(
        f"<li><strong>{html.escape(clean_generated_text(achievement_heading(h)))}</strong> {html.escape(clean_generated_text(b))}</li>"
        for h, b in achievements
    )

    skills_html_parts = []
    for grp_title, items in skill_groups:
        cleaned_items = [repair_skill_line(public_skill_text(i)) for i in items]
        cleaned_items = [item for item in cleaned_items if item]
        if not cleaned_items:
            continue
        lis = "\n".join(f"<li>{html.escape(clean_generated_text(i))}</li>" for i in cleaned_items)
        skills_html_parts.append(
            f"<div class='skill-group'><h3>{html.escape(clean_generated_text(grp_title))}</h3><ul>{lis}</ul></div>"
        )
    skills_html = "\n".join(skills_html_parts)

    if not iam_bullets:
        iam_bullets = [
            "Handled joiner, mover and leaver requests in ServiceNow, giving new starters access and "
            "removing access when staff left.",
            "Managed user accounts and security groups in Active Directory and Microsoft Entra ID, and "
            "helped users with multi-factor authentication.",
            "Prepared quarterly access review campaigns in SailPoint IdentityIQ and followed up with "
            "managers who had outstanding reviews.",
            "Worked with department managers to map job roles to standard access and remove permissions "
            "people no longer needed.",
            "Managed privileged accounts and service accounts, checking that each account had a named owner.",
            "Investigated access problems with business applications and shared folders.",
        ]
        if technical_emphasis:
            iam_bullets = [
                "Handled joiner, mover and leaver requests in ServiceNow, giving new starters access and "
                "removing access when staff left.",
                "Managed user accounts and security groups in Active Directory and Microsoft Entra ID, and "
                "helped users with multi-factor authentication.",
                "Prepared quarterly access review campaigns in SailPoint IdentityIQ and followed up with "
                "managers who had outstanding reviews.",
                "Worked with department managers to map job roles to standard access and remove permissions "
                "people no longer needed.",
                "Managed privileged accounts and service accounts, checking that each account had a named "
                "owner.",
                "Investigated access problems with business applications and shared folders.",
            ]
    if not access_bullets:
        access_bullets = [
            "Created and disabled user accounts in response to approved HR requests.",
            "Kept a record of group membership changes and resolved access tickets for office staff.",
        ]
    if not apprentice_bullets:
        apprentice_bullets = [
            "Supported staff with password resets and new starter equipment while completing an IT "
            "apprenticeship.",
            "Helped colleagues register for multi-factor authentication and recorded unresolved issues for "
            "the senior team.",
        ]

    iam_bullets_html = "\n".join(f"<li>{html.escape(clean_generated_text(b))}</li>" for b in iam_bullets)
    access_bullets_html = "\n".join(
        f"<li>{html.escape(clean_generated_text(b))}</li>" for b in access_bullets
    )
    apprentice_bullets_html = "\n".join(
        f"<li>{html.escape(clean_generated_text(b))}</li>" for b in apprentice_bullets
    )

    edu_lines = "\n".join(
        f"<div class='edu-line'><span class='edu-title'>{html.escape(clean_generated_text(str(e['title'])))}</span>"
        f"<span class='dates'>{html.escape(clean_generated_text(str(e['dates'])))}</span></div>"
        for e in profile.get("education", [])
    )
    edu_lines += (
        "\n<div class='edu-line'><span class='edu-title'>"
        "IT volunteering project at Riverdale College (fictional)"
        "</span><span class='dates'>2024</span></div>"
    )
    certs_str = " | ".join(clean_generated_text(str(c)) for c in profile.get("certifications", []))

    role_label = clean_generated_text(f"{job.get('company', '')} - {job.get('title', '')}")
    draft_ribbon_html = (
        "<div class='draft-ribbon'>DRAFT for Alex to review</div>" if include_draft_watermark else ""
    )
    footer_prefix = "DRAFT for Alex to review | " if include_draft_watermark else ""

    doc = f"""<!DOCTYPE html>
<html lang="en-GB">
<head>
<meta charset="UTF-8">
<title>Alex Morgan - CV ({html.escape(role_label)})</title>
<style>
  @page {{ size: A4 portrait; margin: 0; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
    color: #1f2937;
    background: #fff;
    hyphens: none;
    font-family: Carlito, Calibri, "Liberation Sans", Arial, sans-serif;
    font-size: 10.1pt;
    line-height: 1.31;
  }}
  ul {{ list-style: disc outside; padding-left: 1.15em; }}
  li {{ margin: 0; }}
  .page {{
    width: 210mm;
    height: 296.5mm;
    overflow: hidden;
    position: relative;
    background: #fff;
    padding: 10mm 16mm 16mm 16mm;
    page-break-after: always;
    break-after: page;
  }}
  .page:last-child {{ page-break-after: auto; break-after: auto; }}
  .draft-ribbon {{
    font-size: 7.5pt;
    color: #92400e;
    background: #fef3c7;
    border: 0.6pt solid #f59e0b;
    padding: 1.5pt 6pt;
    border-radius: 2pt;
    margin-bottom: 4pt;
    display: inline-block;
    font-weight: 700;
  }}
  .page-footer {{
    position: absolute;
    left: 0;
    right: 0;
    bottom: 6.5mm;
    text-align: center;
    font-size: 8pt;
    color: #64748b;
  }}
  .page-footer::before {{
    content: "";
    display: block;
    margin: 0 16mm 3mm 16mm;
    border-top: 0.6pt solid #cbd5e1;
  }}
  header {{ text-align: left; margin-bottom: 4pt; }}
  h1 {{
    font-size: 21pt;
    font-weight: 700;
    color: #1b365d;
    letter-spacing: 0.2pt;
    line-height: 1.05;
    margin-bottom: 1pt;
  }}
  .accent {{
    width: 42mm;
    height: 0;
    border-top: 2.4pt solid #0f766e;
    margin: 3pt 0 4pt 0;
  }}
  .subtitle {{
    font-size: 10.2pt;
    font-weight: 700;
    color: #0f766e;
    margin-bottom: 3pt;
  }}
  .contact-box {{
    display: grid;
    grid-template-columns: auto auto auto;
    justify-content: start;
    column-gap: 20pt;
    row-gap: 1pt;
    background: #f4f7f9;
    border: 0.6pt solid #dbe4ec;
    border-left: 2.4pt solid #0f766e;
    border-radius: 3pt;
    padding: 2.5pt 8pt;
    margin-top: 2pt;
    font-size: 8.6pt;
    line-height: 1.35;
    color: #4b5563;
  }}
  .contact-box .ci {{ white-space: nowrap; }}
  .contact-box .cl {{ font-weight: 700; color: #1b365d; }}
  .contact-box .cs {{
    grid-column: 1 / -1;
    border-top: 0.5pt solid #dbe4ec;
    margin-top: 1pt;
    padding-top: 1pt;
    white-space: nowrap;
  }}
  .contact-box a {{
    color: #0f766e;
    text-decoration: underline;
    text-decoration-thickness: 0.5pt;
    text-underline-offset: 1.5pt;
  }}
  .section {{
    color: #1b365d;
    font-size: 9.8pt;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.8pt;
    padding: 1pt 0 1pt 6pt;
    margin: 7pt 0 4.5pt 0;
    border-left: 3.2pt solid #0f766e;
  }}
  .achievements li {{ margin-bottom: 2.8pt; }}
  .skills {{ column-count: 2; column-gap: 14pt; }}
  .skill-group {{ break-inside: avoid; page-break-inside: avoid; margin-bottom: 3.5pt; }}
  .skill-group h3 {{ color: #1b365d; font-size: 9.6pt; margin-bottom: 1pt; }}
  .skill-group li {{ margin-bottom: 0.3pt; font-size: 9.5pt; }}
  .employer-block, .role {{
    break-inside: avoid;
    page-break-inside: avoid;
  }}
  .employer-line, .role-line, .section {{
    break-after: avoid;
    page-break-after: avoid;
  }}
  .employer-line, .role-line, .edu-line {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8pt;
  }}
  .employer, .role-title, .edu-title {{ font-weight: 700; color: #1b365d; }}
  .employer-dates, .dates {{ font-weight: 600; color: #64748b; white-space: nowrap; }}
  .employer-intro {{ font-style: italic; color: #334155; font-size: 9.6pt; }}
  .role {{ margin-top: 5.5pt; }}
  .role ul {{ margin-top: 2pt; }}
  .role li {{ margin-bottom: 2.4pt; font-size: 9.7pt; }}
  .edu-line {{ margin-bottom: 2pt; font-size: 9.6pt; }}
  .certs {{ margin-top: 4pt; font-size: 9.4pt; }}
  @media print {{
    body {{ background: #fff; }}
    .page {{ margin: 0; box-shadow: none; }}
  }}
</style>
</head>
<body>
<div class='page'>
<div class='content'>
{draft_ribbon_html}
<header>
<h1>{name}</h1>
<div class='accent'></div>
<p class='subtitle'>{html.escape(clean_generated_text(subtitle))}</p>
<div class='contact-box'>
  <span class='ci'><span class='cl'>Location:</span> {location}</span>
  <span class='ci'><span class='cl'>Phone:</span> {phone}</span>
  <span class='ci'><span class='cl'>Email:</span> <a href='mailto:{email_addr}'>{email_addr}</a></span>
  <span class='ci'><span class='cl'>Website:</span> <a href='{html.escape(website)}'>{html.escape(website)}</a></span>
  <span class='ci'><span class='cl'>LinkedIn:</span> <a href='{html.escape(linkedin)}'>{html.escape(linkedin_disp)}</a></span>
  <span class='ci'><span class='cl'>GitHub:</span> <a href='{html.escape(github)}'>{html.escape(github_disp)}</a></span>
  <span class='cs'>{html.escape(clearance_line)}</span>
</div>
</header>
<div class='section'>PROFESSIONAL PROFILE</div>
<p class='profile'>{html.escape(clean_generated_text(profile_text))}</p>
<div class='section'>KEY ACHIEVEMENTS</div>
<ul class='achievements'>
{ach_html}
</ul>
<div class='section'>KEY SKILLS</div>
<div class='skills'>
{skills_html}
</div>
</div>
<div class='page-footer'>{footer_prefix}Alex Morgan - CV | Page 1 of 2</div>
</div>

<div class='page'>
<div class='content'>
<div class='section'>PROFESSIONAL EXPERIENCE</div>
<div class='employer-block'>
<div class='employer-line'><span class='employer'>Severn Valley Logistics (fictional)</span><span class='employer-dates'>April 2022 to November 2026</span></div>
<p class='employer-intro'>Fictional logistics company used to demonstrate CV tailoring.</p>
</div>
<div class='role'>
<div class='role-line'><span class='role-title'>IAM Analyst</span><span class='dates'>March 2024 to November 2026</span></div>
<ul>
{iam_bullets_html}
</ul>
</div>
<div class='role'>
<div class='role-line'><span class='role-title'>Access Administrator</span><span class='dates'>April 2023 to February 2024</span></div>
<ul>
{access_bullets_html}
</ul>
</div>
<div class='role'>
<div class='role-line'><span class='role-title'>IT Support Apprentice</span><span class='dates'>April 2022 to March 2023</span></div>
<ul>
{apprentice_bullets_html}
</ul>
</div>
<div class='section'>EDUCATION AND CERTIFICATIONS</div>
<div class='education'>
{edu_lines}
<p class='certs'><strong>Certifications:</strong> {html.escape(certs_str)}</p>
</div>
</div>
<div class='page-footer'>{footer_prefix}Alex Morgan - CV | Page 2 of 2</div>
</div>
</body>
</html>
"""
    body_without_skills = "\n".join(
        [
            subtitle,
            profile_text,
            " ".join(f"{h} {b}" for h, b in achievements),
            " ".join(iam_bullets),
            " ".join(access_bullets),
            " ".join(apprentice_bullets),
            "Worked at Severn Valley Logistics, a fictional company.",
        ]
    )
    return (clean_generated_text(doc), clean_generated_text(body_without_skills))


def build_ats_keyword_gap_report(
    job_text: str,
    cv_text: str,
    profile: dict[str, Any],
) -> dict[str, list[str]]:
    """Compare JD keywords against the generated CV and tag never-claim gaps as 'do not claim'."""
    jd_low = (job_text or "").lower()
    cv_low = (cv_text or "").lower()
    never_claim_low = [str(x).lower() for x in profile.get("never_claim", [])]

    present: list[str] = []
    missing_ok: list[str] = []
    missing_do_not_claim: list[str] = []

    for term in JD_TRACKED_TERMS:
        tl = term.lower()
        if not re.search(rf"\b{re.escape(tl)}\b", jd_low):
            continue
        is_never = any(tl in nc or nc in tl for nc in never_claim_low if len(nc) >= 3)
        if re.search(rf"\b{re.escape(tl)}\b", cv_low) and not is_never:
            present.append(term)
        elif is_never:
            missing_do_not_claim.append(f"{term} (do not claim)")
        else:
            missing_ok.append(term)

    return {
        "present_in_cv": present,
        "missing_transferable": missing_ok,
        "missing_do_not_claim": missing_do_not_claim,
    }


def _build_suitability_statement(
    job: dict[str, Any], role_family: str, gap_report: dict[str, list[str]]
) -> str:
    title = clean_generated_text(str(job.get("title") or "this role"))
    company = clean_generated_text(str(job.get("company") or "your organisation"))
    matched = (
        ", ".join(gap_report["present_in_cv"][:8])
        or "IAM operations, Active Directory and Microsoft Entra ID"
    )
    return clean_generated_text(
        "DRAFT for Alex to review\n\n"
        f"Suitability Statement for {title} at {company}\n\n"
        f"I am applying for the {title} role at {company}. In my fictional role at Severn Valley Logistics, "
        "I manage user accounts for starters, movers and leavers and prepare quarterly access reviews.\n\n"
        f"Relevant skills: {matched}.\n\n"
        "I coordinated a finance system access migration and wrote PowerShell scripts for routine account changes.\n\n"
        "Kind regards,\nAlex Morgan\nalex.morgan@example.com\n"
    )


def _build_interview_prep_notes(job: dict[str, Any], gap_report: dict[str, list[str]]) -> list[str]:
    title = clean_generated_text(str(job.get("title") or "the role"))
    company = clean_generated_text(str(job.get("company") or "your organisation"))
    notes = [
        f"Role briefing: {title} at {company}. Use examples from the fictional Severn Valley Logistics profile.",
        "STAR story 1 (Project delivery): Finance system access migration for 80 users across three systems.",
        "STAR story 2 (Automation): Role-based access importer saving 20 minutes per batch.",
        "STAR story 3 (Risk control): Weekly permissions report for managers reviewing access.",
    ]
    if gap_report["missing_do_not_claim"]:
        notes.append(
            "Do not claim hands-on experience in: " + ", ".join(gap_report["missing_do_not_claim"]) + "."
        )
    return [clean_generated_text(n) for n in notes]


def fix_clearance_wording(text: str) -> str:
    return clean_generated_text(text or "")


def _repair_transport_failure(reasons: list[str]) -> str:
    """Report a quota or capacity failure only when that was the last real failure."""
    if not reasons:
        return ""
    reason = str(reasons[-1] or "")
    low = reason.lower()
    if any(
        marker in low
        for marker in (
            "503",
            "429",
            "daily quota",
            "daily limit",
            "resource_exhausted",
            "high demand",
            "rate limit",
            "unavailable",
            "timed out",
            "timeout",
        )
    ):
        return reason
    return ""


def plain_cv_failure_reason(raw: str) -> str:
    """Turn a CV failure into a short sentence without raw API dumps."""
    text = clean_generated_text(str(raw or "").strip())
    low = text.lower()
    if not text:
        return "Could not prepare this CV. Try again in a few minutes."
    if "daily quota" in low or "resource_exhausted" in low or "perday" in low or "daily limit" in low:
        return "Could not prepare this CV. Gemini daily limit reached. Try again tomorrow, or keep using flash-lite."
    if "429" in low or "rate limit" in low:
        return "Could not prepare this CV. Gemini asked the app to slow down. Try again in a minute."
    if "timed out" in low or "timeout" in low:
        return "Could not prepare this CV. Gemini took too long to reply. Try again."
    if "503" in low or "unavailable" in low or "high demand" in low or "gemini busy" in low:
        return "Could not prepare this CV. Gemini busy. Try again in a few minutes."
    if "checklist" in low or "never-claim" in low or "does not trace" in low or "unsupported claim" in low:
        return "Could not prepare this CV. The draft did not pass the accuracy checklist."
    if "2 pages" in low:
        return text if text.lower().startswith("could not") else f"Could not prepare this CV. {text}"
    if "gemini_api_key" in low or "not set" in low:
        return "Could not prepare this CV. Gemini is not connected."
    if "api" in low and ("{" in text or "error" in low):
        return "Could not prepare this CV. Gemini could not draft a tailored CV just now."
    if text.lower().startswith("cv needed"):
        text = text.split(".", 1)[-1].strip() or text
    if not text.lower().startswith("could not"):
        return f"Could not prepare this CV. {text}"
    return text


def generate_tailored_pack(
    conn: sqlite3.Connection,
    job_id: int,
    settings: Settings | None = None,
    use_gemini: bool = True,
    include_draft_watermark: bool = False,
    gemini_client: Any | None = None,
    fetch_client: Any | None = None,
) -> dict[str, Any]:
    """Generate and persist a full Tailored Application Pack (Layout C HTML + PDF, gap report, suitability, prep)."""
    s = settings or get_settings()
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"Job {job_id} not found")
    job = dict(row)
    profile = load_profile(s)

    role_family = job.get("role_family") or classify_role_family(
        job.get("title", ""), job.get("description", "")
    )
    technical_emphasis = role_family in (
        "app_support_2nd_line",
        "iam_engineer_bridge",
        "access_admin",
        "general_it",
    )

    job_title = clean_generated_text(str(job.get("title") or "this role"))
    det_subtitle = f"{job_title} | {SUBTITLE_BY_FAMILY.get(role_family, SUBTITLE_BY_FAMILY['other'])}"
    det_profile_text = _tailor_profile_to_job(
        _build_profile_paragraph(role_family, technical_emphasis),
        job,
        profile,
    )
    subtitle = det_subtitle
    profile_text = det_profile_text
    suitability_override = ""
    prep_override: list[str] = []
    mode = "cv_needed"
    gemini_model = ""
    gemini_fallback_reasons: list[str] = []
    gemini_attempted = bool(use_gemini and s.gemini_api_key)
    attempt_log: list[dict[str, Any]] = []

    def _busy_count() -> int:
        return sum(1 for item in attempt_log if item.get("busy"))

    def _attempt_summary() -> str:
        models = [str(item.get("model") or "") for item in attempt_log if item.get("model")]
        if not models:
            return ""
        return f" Tried {len(models)} time(s): {', '.join(models)}."

    def _fail(reason: str, extra: list[str] | None = None) -> dict[str, Any]:
        reasons = list(gemini_fallback_reasons)
        if extra:
            reasons.extend(extra)
        if reason and reason not in reasons:
            reasons.append(reason)
        plain = plain_cv_failure_reason(reason) + _attempt_summary()
        if "gemini busy" in plain.lower() and "checklist" in reason.lower():
            plain = plain_cv_failure_reason(reason) + _attempt_summary()
        from app.engine.gemini import forget_cv_tailor_cache

        forget_cv_tailor_cache(conn)
        mark_job_cv_needed(conn, job_id, plain)
        kept = job_tailored_cv(conn, job_id)
        if kept.get("ok"):
            plain = "last attempt failed, previous tailored CV kept." + _attempt_summary()
        return {
            "ok": False,
            "cv_needed": not bool(kept.get("ok")),
            "export_id": int(kept.get("export_id") or 0),
            "draft_label": "DRAFT for Alex to review",
            "mode": "cv_needed" if not kept.get("ok") else "kept_previous",
            "reason": plain,
            "attempt_count": len(attempt_log),
            "models_tried": [str(item.get("model") or "") for item in attempt_log],
            "busy_count": _busy_count(),
            "kept_previous_cv": bool(kept.get("ok")),
            "gemini_fallback_reasons": reasons,
            "pack_dir": "",
            "cv_html_path": "",
            "cv_pdf_path": "",
            "pdf_ok": False,
            "pdf_message": plain,
            "suitability_text": "",
            "interview_prep": [],
            "ats_keyword_gap": {},
            "accuracy_check": {"passed": False, "flagged_phrases": reasons},
        }

    job, advert_reason = ensure_full_job_description(conn, job, client=fetch_client)
    if advert_reason:
        return _fail(advert_reason)

    if not gemini_attempted:
        return _fail("A tailored CV needs Gemini. The local draft is not treated as tailored.")

    def _draft(feedback: str = "") -> dict[str, Any] | None:
        return draft_cv_with_model_fallback(
            conn,
            job,
            settings=s,
            client=gemini_client,
            failure_reasons=gemini_fallback_reasons,
            feedback=feedback,
            attempt_log=attempt_log,
        )

    def _apply_draft(
        gem_payload: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[str], str, str, str, list[str]]:
        next_subtitle = headline_for_job(job, gem_payload["subtitle"])
        next_profile = fix_clearance_wording(gem_payload["profile_summary"])
        next_suitability = clean_generated_text(
            "DRAFT for Alex to review\n\n" + gem_payload["suitability_statement"]
        )
        next_prep = list(gem_payload.get("interview_prep") or [])
        if job_title.lower() not in next_subtitle.lower():
            next_subtitle = clean_generated_text(f"{job_title} | {next_subtitle}")
        if (
            str(job.get("company") or "").strip()
            and str(job.get("company")).lower() not in next_profile.lower()
        ):
            next_profile = clean_generated_text(
                next_profile.rstrip()
                + f" This CV is tailored for the {job_title} role at {job.get('company')}."
            )
        next_profile = repair_skill_claims(neutralize_puffery(next_profile))
        next_suitability = repair_skill_claims(neutralize_puffery(next_suitability))
        next_prep = [repair_skill_claims(neutralize_puffery(note)) for note in next_prep]
        next_sections, next_flags = resolve_tailored_sections(
            gem_payload,
            advert=f"{job.get('title', '')}\n{job.get('description', '')}",
        )
        return next_sections, next_flags, next_subtitle, next_profile, next_suitability, next_prep

    gem = _draft()
    if not gem:
        reason = (
            gemini_fallback_reasons[-1]
            if gemini_fallback_reasons
            else "Gemini could not draft a tailored CV."
        )
        return _fail(reason)
    mode = "gemini"
    gemini_model = str(gem.get("model") or s.gemini_model_deep)
    sections, section_flags, subtitle, profile_text, suitability_override, prep_override = _apply_draft(gem)

    if sections is not None and sections.get("generic_selection"):
        gemini_fallback_reasons.append("The first draft reused a generic achievement or skill set.")
        repaired = _draft(
            "The last selection overlapped the generic default set, or used the full IAM bullet pool. "
            "Choose 4 to 6 IAM bullets and a different subset ranked by this advert, with a justification for each pick."
        )
        if repaired:
            gem = repaired
            gemini_model = str(gem.get("model") or gemini_model)
            sections, section_flags, subtitle, profile_text, suitability_override, prep_override = (
                _apply_draft(gem)
            )

    if sections is None:
        gemini_fallback_reasons.extend(section_flags)
        repaired = _draft("The CV checklist failed: " + "; ".join(section_flags))
        if repaired:
            gem = repaired
            gemini_model = str(gem.get("model") or gemini_model)
            sections, section_flags, subtitle, profile_text, suitability_override, prep_override = (
                _apply_draft(gem)
            )
        if sections is None:
            transport = _repair_transport_failure(gemini_fallback_reasons)
            if transport:
                return _fail(transport)
            return _fail("The CV checklist failed: " + "; ".join(section_flags))

    achievements = sections["achievements"]
    skill_groups = sections["skill_groups"]

    cv_html, body_without_skills = _render_layout_c_cv_html(
        job=job,
        profile=profile,
        subtitle=subtitle,
        profile_text=profile_text,
        achievements=achievements,
        skill_groups=skill_groups,
        technical_emphasis=technical_emphasis,
        include_draft_watermark=include_draft_watermark,
        iam_bullets=sections["iam_bullets"],
        access_bullets=sections["access_bullets"],
        apprentice_bullets=sections["apprentice_bullets"],
    )

    gap_report = build_ats_keyword_gap_report(
        f"{job.get('title', '')}\n{job.get('description', '')}",
        cv_html,
        profile,
    )
    suitability = suitability_override or _build_suitability_statement(job, role_family, gap_report)
    interview_prep = prep_override or _build_interview_prep_notes(job, gap_report)

    profile_text = repair_skill_claims(profile_text)
    suitability = repair_skill_claims(suitability)
    interview_prep = [repair_skill_claims(note) for note in interview_prep]
    cv_html, body_without_skills = _render_layout_c_cv_html(
        job=job,
        profile=profile,
        subtitle=subtitle,
        profile_text=profile_text,
        achievements=achievements,
        skill_groups=skill_groups,
        technical_emphasis=technical_emphasis,
        include_draft_watermark=include_draft_watermark,
        iam_bullets=sections["iam_bullets"],
        access_bullets=sections["access_bullets"],
        apprentice_bullets=sections["apprentice_bullets"],
    )
    check_full = f"{cv_html}\n{suitability}\n" + "\n".join(interview_prep)
    allowed = f"{job.get('title', '')} {job.get('company', '')}"
    accuracy = run_accuracy_check(
        f"{body_without_skills}\n{suitability}",
        check_full,
        profile,
        allowed_text=allowed,
        check_unsupported_claims=True,
    )
    if not accuracy.passed:
        gemini_fallback_reasons.extend(accuracy.flagged_phrases)
        repaired = _draft("The CV checklist failed: " + "; ".join(accuracy.flagged_phrases))
        if repaired:
            gem = repaired
            gemini_model = str(gem.get("model") or gemini_model)
            sections, section_flags, subtitle, profile_text, suitability_override, prep_override = (
                _apply_draft(gem)
            )
            if sections is None:
                gemini_fallback_reasons.extend(section_flags)
            if sections is not None:
                achievements = sections["achievements"]
                skill_groups = sections["skill_groups"]
                cv_html, body_without_skills = _render_layout_c_cv_html(
                    job=job,
                    profile=profile,
                    subtitle=subtitle,
                    profile_text=profile_text,
                    achievements=achievements,
                    skill_groups=skill_groups,
                    technical_emphasis=technical_emphasis,
                    include_draft_watermark=include_draft_watermark,
                    iam_bullets=sections["iam_bullets"],
                    access_bullets=sections["access_bullets"],
                    apprentice_bullets=sections["apprentice_bullets"],
                )
                suitability = suitability_override or _build_suitability_statement(
                    job, role_family, gap_report
                )
                interview_prep = prep_override or _build_interview_prep_notes(job, gap_report)
                check_full = f"{cv_html}\n{suitability}\n" + "\n".join(interview_prep)
                accuracy = run_accuracy_check(
                    f"{body_without_skills}\n{suitability}",
                    check_full,
                    profile,
                    allowed_text=allowed,
                    check_unsupported_claims=True,
                )
        if sections is None:
            transport = _repair_transport_failure(gemini_fallback_reasons)
            if transport:
                return _fail(transport)
            return _fail("The CV checklist failed: " + "; ".join(section_flags or accuracy.flagged_phrases))
        if not accuracy.passed:
            suitability = drop_offending_sentences(suitability, profile)
            interview_prep = [drop_offending_sentences(note, profile) for note in interview_prep]
            interview_prep = [note for note in interview_prep if note]
            profile_text = drop_offending_sentences(profile_text, profile)
            cv_html, body_without_skills = _render_layout_c_cv_html(
                job=job,
                profile=profile,
                subtitle=subtitle,
                profile_text=profile_text,
                achievements=achievements,
                skill_groups=skill_groups,
                technical_emphasis=technical_emphasis,
                include_draft_watermark=include_draft_watermark,
                iam_bullets=sections["iam_bullets"],
                access_bullets=sections["access_bullets"],
                apprentice_bullets=sections["apprentice_bullets"],
            )
            check_full = f"{cv_html}\n{suitability}\n" + "\n".join(interview_prep)
            accuracy = run_accuracy_check(
                f"{body_without_skills}\n{suitability}",
                check_full,
                profile,
                allowed_text=allowed,
                check_unsupported_claims=True,
            )
        if not accuracy.passed:
            transport = _repair_transport_failure(gemini_fallback_reasons)
            if transport:
                return _fail(transport)
            return _fail("The CV checklist failed: " + "; ".join(accuracy.flagged_phrases))

    tailored_ok, tailored_reason = pack_uses_job_description(job, f"{cv_html}\n{suitability}", profile)
    if not tailored_ok:
        return _fail(tailored_reason)

    # Save pack files under data/exports/<timestamp>_<slug>/
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    slug = f"pack-{job_id}-{_slugify(str(job.get('company', '')))}-{_slugify(str(job.get('title', '')))}"
    pack_dir = s.exports_dir / f"{ts}-{slug}"
    pack_dir.mkdir(parents=True, exist_ok=True)

    cv_filename = f"Alex-Morgan-CV-{job_id}-{_slugify(str(job.get('company', '')))}-{_slugify(str(job.get('title', '')))}.pdf"
    cv_html_path = pack_dir / "cv-draft.html"
    cv_pdf_path = pack_dir / cv_filename
    suitability_path = pack_dir / "suitability-statement.txt"
    prep_path = pack_dir / "interview-prep.md"
    gap_path = pack_dir / "ats-keyword-gap.json"

    cv_html_path.write_text(cv_html, encoding="utf-8")
    suitability_path.write_text(suitability, encoding="utf-8")
    prep_md = clean_generated_text(
        "# DRAFT for Alex to review - Interview Prep Notes\n\n"
        + "\n".join(f"- {n}" for n in interview_prep)
        + "\n"
    )
    prep_path.write_text(prep_md, encoding="utf-8")
    gap_path.write_text(
        json.dumps(
            {
                "draft_label": "DRAFT for Alex to review",
                "mode": mode,
                "gemini_model": gemini_model,
                "gemini_fallback_reasons": gemini_fallback_reasons,
                "accuracy_check": asdict(accuracy),
                "ats_keyword_gap": gap_report,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    pdf_res = render_html_to_pdf(cv_html_path, cv_pdf_path, settings=s)
    if not pdf_res.ok:
        return _fail(f"PDF render failed: {pdf_res.message}")
    page_count = pdf_res.page_count or count_pdf_pages(cv_pdf_path)
    if page_count != 2:
        return _fail(f"The PDF must be exactly 2 pages, but this one has {page_count}.")
    if is_generic_cv_filename(str(cv_pdf_path)) or is_generic_cv_filename(cv_filename):
        return _fail("The generic base CV cannot be used.")

    meta = {
        "mode": mode,
        "gemini_model": gemini_model,
        "ok": True,
        "cv_needed": False,
        "draft_label": "DRAFT for Alex to review",
        "gemini_fallback_reasons": gemini_fallback_reasons,
        "accuracy_check": asdict(accuracy),
        "ats_keyword_gap": gap_report,
        "selection_justifications": sections.get("selection_justifications") or [],
        "achievement_fact_ids": sections.get("achievement_fact_ids") or [],
        "skill_fact_ids": sections.get("skill_fact_ids") or [],
        "suitability_path": str(suitability_path),
        "prep_path": str(prep_path),
        "gap_path": str(gap_path),
        "pdf_message": pdf_res.message,
        "page_count": page_count,
        "cv_filename": cv_filename,
        "tailored": True,
        "attempt_count": len(attempt_log),
        "models_tried": [str(item.get("model") or "") for item in attempt_log],
        "busy_count": _busy_count(),
    }
    cur = conn.execute(
        """
        INSERT INTO exports_log (export_type, job_id, title, html_path, pdf_path, meta_json, created_at)
        VALUES ('tailored_pack', ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            clean_generated_text(f"{job.get('company', '')} - {job.get('title', '')}"),
            str(cv_html_path),
            str(cv_pdf_path),
            json.dumps(meta),
            utc_now_iso(),
        ),
    )
    export_id = int(cur.lastrowid or 0)
    mark_job_cv_ready(
        conn,
        job_id,
        filename=cv_filename,
        path=str(cv_pdf_path),
        export_id=export_id,
    )

    return {
        "ok": True,
        "cv_needed": False,
        "export_id": export_id,
        "draft_label": "DRAFT for Alex to review",
        "mode": mode,
        "gemini_model": gemini_model,
        "gemini_fallback_reasons": gemini_fallback_reasons,
        "pack_dir": str(pack_dir),
        "experience_fact_ids": sections["experience_fact_ids"],
        "achievement_fact_ids": sections["achievement_fact_ids"],
        "skill_fact_ids": sections.get("skill_fact_ids") or [],
        "selection_justifications": sections.get("selection_justifications") or [],
        "cv_html_path": str(cv_html_path),
        "cv_pdf_path": str(cv_pdf_path),
        "cv_filename": cv_filename,
        "pdf_ok": True,
        "pdf_message": pdf_res.message,
        "page_count": page_count,
        "suitability_text": suitability,
        "interview_prep": interview_prep,
        "ats_keyword_gap": gap_report,
        "accuracy_check": asdict(accuracy),
        "reason": "",
        "attempt_count": len(attempt_log),
        "models_tried": [str(item.get("model") or "") for item in attempt_log],
        "busy_count": _busy_count(),
    }
