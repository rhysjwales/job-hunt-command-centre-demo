"""Normalisation utilities: British text cleaning, dates, salaries, titles, companies, boards, and role families."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


@dataclass(frozen=True)
class ParsedDate:
    iso: str | None
    uncertain: bool


@dataclass(frozen=True)
class ParsedSalary:
    min_amount: float | None
    max_amount: float | None
    period: str  # annual | day | hour | unknown
    currency: str
    employment_type: str  # permanent | contract | ftc | unknown
    ir35_status: str  # inside | outside | ""
    estimated: bool = False


def clean_generated_text(text: str) -> str:
    """Normalise U+2014 (em dash) and U+2013 (en dash) out of any generated text."""
    if not text:
        return ""
    out = text.replace("\u2014", " - ").replace("\u2013", "-")
    # Collapse double spaces around hyphens where appropriate
    out = re.sub(r"  +", " ", out)
    return out


def html_to_plain_text(raw_html: str) -> str:
    """Safely unescape (handling double-escaped Greenhouse HTML) and strip HTML tags to clean plain text."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    # Greenhouse often double-escapes HTML tags
    if "&lt;" in unescaped or "&gt;" in unescaped:
        unescaped = html.unescape(unescaped)
    soup = BeautifulSoup(unescaped, "lxml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    # Break lines only at block-level elements so inline tags (links, bold) do not split sentences.
    block_tags = [
        "p",
        "div",
        "li",
        "ul",
        "ol",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "table",
        "section",
        "article",
        "header",
        "footer",
        "blockquote",
        "pre",
    ]
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(block_tags):
        tag.insert_before("\n- " if tag.name == "li" else "\n")
        tag.insert_after("\n")
    text = soup.get_text(" ")
    lines = [re.sub(r"[ \t\r\f\v\xa0]+", " ", line).strip() for line in text.split("\n")]
    lines = [re.sub(r"\s+([,.;:)])", r"\1", line) for line in lines]
    return "\n".join(line for line in lines if line and line != "-")


def parse_flexible_date(raw: str | None) -> ParsedDate:
    """Parse messy dates such as '30 Nov 2026', '2026-12-12', '25 Sep 2026 ?', 'Sep 2026 ?', ISO timestamps."""
    if not raw:
        return ParsedDate(iso=None, uncertain=False)
    s = raw.strip()
    if not s:
        return ParsedDate(iso=None, uncertain=False)

    uncertain = "?" in s or "approx" in s.lower() or "~" in s
    cleaned = s.replace("?", "").replace("~", "").strip()
    # Strip trailing notes in parentheses e.g. '2027-01-03 (interview 11 Jan)'
    cleaned = re.sub(r"\s*\(.*?\)\s*", " ", cleaned).strip()

    # ISO timestamp or YYYY-MM-DD
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", cleaned)
    if m_iso:
        try:
            d = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            return ParsedDate(iso=d.isoformat(), uncertain=uncertain)
        except ValueError:
            pass

    # UK DD/MM/YYYY
    m_uk = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", cleaned)
    if m_uk:
        try:
            d = date(int(m_uk.group(3)), int(m_uk.group(2)), int(m_uk.group(1)))
            return ParsedDate(iso=d.isoformat(), uncertain=uncertain)
        except ValueError:
            pass

    # D Mon YYYY or DD Month YYYY
    m_dmy = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})", cleaned)
    if m_dmy:
        mon = MONTH_MAP.get(m_dmy.group(2).lower())
        if mon:
            try:
                d = date(int(m_dmy.group(3)), mon, int(m_dmy.group(1)))
                return ParsedDate(iso=d.isoformat(), uncertain=uncertain)
            except ValueError:
                pass

    # Month YYYY only (e.g. 'Sep 2026 ?') -> 1st of month, mark uncertain
    m_my = re.search(r"^([A-Za-z]{3,9})\s+(\d{4})$", cleaned)
    if m_my:
        mon = MONTH_MAP.get(m_my.group(1).lower())
        if mon:
            try:
                d = date(int(m_my.group(2)), mon, 1)
                return ParsedDate(iso=d.isoformat(), uncertain=True)
            except ValueError:
                pass

    # Unix timestamp in ms (e.g., Lever createdAt)
    if cleaned.isdigit() and len(cleaned) >= 10:
        try:
            ts = int(cleaned)
            if ts > 10_000_000_000:
                ts = ts // 1000
            dt = datetime.fromtimestamp(ts)
            return ParsedDate(iso=dt.date().isoformat(), uncertain=uncertain)
        except (ValueError, OSError):
            pass

    return ParsedDate(iso=None, uncertain=uncertain)


def _parse_money_token(num_str: str, has_k: bool) -> float | None:
    try:
        val = float(num_str.replace(",", ""))
    except ValueError:
        return None
    if has_k:
        val *= 1000.0
    return val


_NON_PAY_SCALE_AFTER_RE = re.compile(
    r"^\s*(?:\+?\s*)?(?:bn|billion|mn|million|trillion|m\+|b\+|t\+|bn\+|k\+\s*(?:customers?|users?|clients?|businesses?|merchants?|people|employees?|members?|homes?|companies|organisations?))\b",
    flags=re.I,
)
_NON_PAY_SHORT_SCALE_RE = re.compile(r"^\s*(?:b|m)\b(?!\s*/)", flags=re.I)

_NON_PAY_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"processed|processing|raised|funding|fundraise|lent|loaned|lending|"
    r"valuation|revenue|arr|turnover|market\s+cap|assets\s+under\s+management|\ba\s*u\s*m\b|"
    r"customers?|users?|merchants?|businesses|clients?\s+worldwide|"
    r"learning\s+budget|training\s+budget|development\s+budget|education\s+budget|"
    r"wellness|wellbeing|stipend|allowance|wfh\s+budget|home\s+office|"
    r"referral\s+bonus|sign[\s-]*on|signing\s+bonus|relocation|"
    r"series\s+[a-f]|invested|backed\s+by|donated|charity|cashback|overdraft|credit\s+limit"
    r")\b",
    flags=re.I,
)

_SALARY_KEYWORD_RE = re.compile(
    r"(?:"
    r"\b(?:salary|salaries|pay\s+range|pay\s+band|base\s+salary|base\s+pay|"
    r"compensation|remuneration|package|ote|per\s+annum|per\s+year|p\.?a\.?|"
    r"per\s+day|day\s+rate|daily\s+rate|per\s+hour|hourly\s+rate|starting\s+at|"
    r"ranges?\s+from|between)\b|💰"
    r")",
    flags=re.I,
)

_CURR_SYMBOL_MAP = {
    "£": "GBP",
    "gbp": "GBP",
    "$": "USD",
    "us$": "USD",
    "usd": "USD",
    "€": "EUR",
    "eur": "EUR",
}


def _currency_from_token(tok: str) -> str:
    return _CURR_SYMBOL_MAP.get(tok.strip().lower(), "GBP")


def _detect_local_period(local_text: str, is_short: bool, full_low: str) -> str:
    """Detect explicit period near a matched amount (or in short tracker strings)."""
    target = full_low if is_short else local_text.lower()
    if re.search(r"(/|\bper\s+|\bp\.?\s*)(hr|hour|hourly)\b|\bhourly\b", target):
        return "hour"
    if re.search(r"(/|\bper\s+|\bp\.?\s*)(day|d)\b|\bday\s+rate\b|\bdaily\s+rate\b|\bpd\b", target):
        return "day"
    if re.search(
        r"(/|\bper\s+)(yr|year|annum|pa)\b|\bp\.?a\.?\b|\bannual(?:ly)?\b|\bsalary\b|\bbase\b", target
    ):
        return "annual"
    return "unknown"


def _is_plausible_pay(min_val: float, max_val: float, period: str) -> bool:
    if min_val <= 0 or max_val <= 0:
        return False
    if period == "hour":
        return min_val >= 8.0 and max_val <= 150.0
    if period == "day":
        return min_val >= 80.0 and max_val <= 2000.0
    if period == "annual":
        return min_val >= 10000.0 and max_val <= 500000.0
    return False


def parse_salary_text(raw: str | None, estimated: bool = False) -> ParsedSalary:
    """Parse UK/international salary strings and job descriptions safely without matching company metrics."""
    if not raw or not raw.strip():
        return ParsedSalary(None, None, "unknown", "GBP", "unknown", "", estimated)

    # Normalise spaces, join numbers split across line breaks like "96\n,200" or "96,\n200"
    text = raw.replace("\u00a0", " ").replace("\u202f", " ").strip()
    text = re.sub(r"(\d)\s*,\s*(\d{3})\b", r"\1,\2", text)
    text = re.sub(r"(\d)\s*\.\s*(\d{2})\b", r"\1.\2", text)
    low = text.lower()
    is_short = len(text) <= 220

    # Employment type
    emp_type = "unknown"
    if re.search(r"\b(ftc|fixed[\s-]*term)\b", low):
        emp_type = "ftc"
    elif re.search(r"\b(contract|contractor|umbrella|ir35|day rate|inside ir35|outside ir35)\b", low):
        emp_type = "contract"
    elif re.search(r"\b(permanent|perm|full[\s-]*time)\b", low):
        emp_type = "permanent"

    # IR35 status
    ir35 = ""
    if "inside ir35" in low:
        ir35 = "inside"
    elif "outside ir35" in low:
        ir35 = "outside"

    # Normalise range separators (including dashes split across newlines like "$112,500 / $168,750")
    norm = text.replace("\u2013", "-").replace("\u2014", "-")
    norm = re.sub(r"\s*-\s*", " - ", norm)

    # Remove non-salary numeric noise in short strings / everywhere safely
    scrubbed = re.sub(r"\b\d{1,2}\s*[- ]?(month|months|mth|mths|wk|week|weeks)\b", " ", norm, flags=re.I)
    scrubbed = re.sub(r"\b(band|grade|level)\s*\d+\b", " ", scrubbed, flags=re.I)
    scrubbed = re.sub(r"\bir35\b", " ", scrubbed, flags=re.I)

    # Currency token: symbol (£, US$, $, €) or ISO code (GBP, USD, EUR)
    curr_pre = r"(?:US\$|[£$€]|(?:GBP|USD|EUR)\s+)"
    num_pat = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"

    # Candidate tuples: (rank_score, pos, min_val, max_val, period, currency)
    candidates: list[tuple[int, int, float | None, float | None, str, str]] = []
    consumed_spans: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in consumed_spans)

    def _evaluate_candidate(
        start: int,
        end: int,
        v1: float | None,
        v2: float | None,
        curr_tok: str,
        is_range: bool,
        up_to: bool = False,
    ) -> None:
        if v1 is None:
            return
        hi_val = v2 if v2 is not None else v1
        lo_val = min(v1, hi_val)
        hi_val = max(v1, hi_val)

        after = scrubbed[end : min(len(scrubbed), end + 70)]
        before = scrubbed[max(0, start - 70) : start]
        nearby = f"{before} {after}"

        # Ignore scale multipliers right after the figure (bn, billion, million, m+, k+ customers)
        if _NON_PAY_SCALE_AFTER_RE.match(after) or _NON_PAY_SHORT_SCALE_RE.match(after):
            return
        # Ignore company/funding/benefit metrics in surrounding context unless a strong salary keyword is immediately adjacent
        immediate_ctx = (
            f"{scrubbed[max(0, start - 30) : start]} {scrubbed[end : min(len(scrubbed), end + 35)]}"
        )
        if _NON_PAY_CONTEXT_RE.search(immediate_ctx):
            return
        if (
            not is_short
            and _NON_PAY_CONTEXT_RE.search(nearby)
            and not _SALARY_KEYWORD_RE.search(immediate_ctx)
        ):
            return

        local_period = _detect_local_period(
            f"{scrubbed[max(0, start - 35) : start]} {scrubbed[end : min(len(scrubbed), end + 35)]}",
            is_short=is_short,
            full_low=low,
        )

        # In long JDs, do NOT guess a small number (<10k) is hourly/daily unless an explicit hour/day cue is present
        if local_period == "unknown":
            if not is_short and hi_val < 10000:
                return
            period = infer_salary_period(lo_val, hi_val, "unknown")
        else:
            period = local_period

        if not _is_plausible_pay(lo_val, hi_val, period):
            # If period was marked 'annual' only because 'salary' appeared nearby, check if explicit day/hr failed
            return

        currency = _currency_from_token(curr_tok)
        rank = 0
        if _SALARY_KEYWORD_RE.search(f"{before} {after}"):
            rank += 10
        if _SALARY_KEYWORD_RE.search(immediate_ctx):
            rank += 6
        if is_range:
            rank += 4
        if currency == "GBP":
            rank += 2

        min_out: float | None = None if (up_to and not is_range) else lo_val
        max_out: float | None = hi_val
        candidates.append((rank, start, min_out, max_out, period, currency))
        consumed_spans.append((start, end))

    # 1. Explicit prefix-currency ranges: £42,914 - £46,182, £400 - 450/day, EUR 68,400 to EUR 96,200, £32-37k
    range_pat = re.compile(
        rf"(?P<c1>{curr_pre})\s*(?P<n1>{num_pat})\s*(?P<k1>[kK])?\s*(?:-|to)\s*(?P<c2>{curr_pre})?\s*(?P<n2>{num_pat})\s*(?P<k2>[kK])?(?P<post_curr>\s*(?:GBP|USD|EUR)\b)?",
        flags=re.I,
    )
    for m in range_pat.finditer(scrubbed):
        n1_raw = m.group("n1")
        n2_raw = m.group("n2")
        k1 = bool(m.group("k1"))
        k2 = bool(m.group("k2"))
        if not k1 and k2:
            try:
                if float(n1_raw.replace(",", "")) < 200:
                    k1 = True
            except ValueError:
                pass
        v1 = _parse_money_token(n1_raw, k1)
        v2 = _parse_money_token(n2_raw, k2)
        c_tok = m.group("post_curr") or m.group("c1") or m.group("c2") or "£"
        _evaluate_candidate(m.start(), m.end(), v1, v2, c_tok, is_range=True)

    # 2. Suffix-currency ranges: e.g. "94,000 to 100,000 EUR" or "50,000 - 65,000 GBP"
    suffix_range_pat = re.compile(
        rf"\b(?P<n1>{num_pat})\s*(?P<k1>[kK])?\s*(?:-|to)\s*(?P<n2>{num_pat})\s*(?P<k2>[kK])?\s*(?P<curr>GBP|USD|EUR)\b",
        flags=re.I,
    )
    for m in suffix_range_pat.finditer(scrubbed):
        if _overlaps(m.start(), m.end()):
            continue
        k1 = bool(m.group("k1"))
        k2 = bool(m.group("k2"))
        if not k1 and k2:
            try:
                if float(m.group("n1").replace(",", "")) < 200:
                    k1 = True
            except ValueError:
                pass
        v1 = _parse_money_token(m.group("n1"), k1)
        v2 = _parse_money_token(m.group("n2"), k2)
        _evaluate_candidate(m.start(), m.end(), v1, v2, m.group("curr"), is_range=True)

    # 3. Single prefix-currency figures: £50k, £425/day, up to £31,500, EUR 70,000
    single_pat = re.compile(
        rf"(?P<c1>{curr_pre})\s*(?P<n1>{num_pat})\s*(?P<k1>[kK])?(?P<post_curr>\s*(?:GBP|USD|EUR)\b)?",
        flags=re.I,
    )
    for m in single_pat.finditer(scrubbed):
        if _overlaps(m.start(), m.end()):
            continue
        v1 = _parse_money_token(m.group("n1"), bool(m.group("k1")))
        c_tok = m.group("post_curr") or m.group("c1") or "£"
        before_short = scrubbed[max(0, m.start() - 18) : m.start()].lower()
        up_to = "up to" in before_short or (is_short and "up to" in low)
        _evaluate_candidate(m.start(), m.end(), v1, v1, c_tok, is_range=False, up_to=up_to)

    if not candidates:
        return ParsedSalary(None, None, "unknown", "GBP", emp_type, ir35, estimated)

    # Sort by highest rank, then earliest position in text
    candidates.sort(key=lambda c: (-c[0], c[1]))
    _, _, min_val, max_val, period, currency = candidates[0]

    return ParsedSalary(
        min_amount=min_val,
        max_amount=max_val,
        period=period,
        currency=currency,
        employment_type=emp_type,
        ir35_status=ir35,
        estimated=estimated,
    )


def infer_salary_period(
    min_val: float | None,
    max_val: float | None,
    explicit_period: str = "unknown",
) -> str:
    """Infer annual vs day vs hour when an API (like Adzuna) does not declare a period."""
    if explicit_period in ("annual", "day", "hour"):
        return explicit_period
    ref = max_val if max_val is not None else min_val
    if ref is None:
        return "unknown"
    if ref <= 120:
        return "hour"
    if ref < 2000:
        return "day"
    return "annual"


def is_aftermarket_iam(title: str, description: str = "") -> bool:
    """Detect automotive 'Independent Aftermarket (IAM)' acronym collision so it is never treated as Identity & Access Management."""
    t_low = (title or "").lower()
    d_low = (description or "").lower()[:2500]
    combined = f"{t_low}\n{d_low}"
    if "independent aftermarket" in combined:
        return True
    return bool(
        "aftermarket" in combined
        and (
            re.search(r"\biam\b", t_low)
            or any(k in combined for k in ("automotive", "vehicle", "spare parts", "garage", "workshop"))
        )
    )


_OUT_OF_SCOPE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("credit", re.compile(r"\bcredit\b", re.I)),
    ("data_science", re.compile(r"\b(?:data\s+scien(?:tist|ce)|machine\s+learning|ml\s+engineer)\b", re.I)),
    (
        "executive_leadership",
        re.compile(
            r"\b(?:director|vp|vice\s+president|head\s+of|co[\s-]*head|chief\s+\w+\s+officer|ciso|cto|cio|cfo)\b",
            re.I,
        ),
    ),
    (
        "staff_principal_senior_track",
        re.compile(
            r"\b(?:senior\s+staff|senior\s+principal|staff\s+(?:software|backend|frontend|platform|product|security|data|engineer|scientist)|principal\s+(?:engineer|consultant|architect|application|product|security)|technical\s+architect|solutions?\s+architect)\b",
            re.I,
        ),
    ),
    (
        "product_design",
        re.compile(
            r"\b(?:product\s+(?:manager|designer|owner|operations)|(?:ux|ui)\s+designer|product\s+(?:&|and)\s+engineering\s+operations)\b",
            re.I,
        ),
    ),
    (
        "commercial_marketing_sales",
        re.compile(
            r"\b(?:marketing|growth|gtm|go[\s-]*to[\s-]*market|revenue\s+operations|commercial\s+specialist|account\s+executive|sales\b|business\s+development|area\s+development\s+manager)\b",
            re.I,
        ),
    ),
    (
        "finance_treasury_fincrime",
        re.compile(
            r"\b(?:treasury|financial\s+control|financial\s+reporting|regulatory\s+reporting|finance\s+risk|fincrime|financial\s+crime|fraud\s+operations|deposit\s+operations|third[\s-]*party\s+risk|tax\s+manager|accountant|accounting)\b",
            re.I,
        ),
    ),
    (
        "people_hr_complaints",
        re.compile(
            r"\b(?:people\s+operations|people\s+governance|human\s+resources|hr\s+business|talent\s+acquisition|recruiter|operations\s+manager,\s*complaints)\b",
            re.I,
        ),
    ),
    (
        "mechanical_electrical_automotive_purchasing",
        re.compile(
            r"\b(?:automotive|independent\s+aftermarket|aftermarket|mechanical|electrical\s+(?:maintenance|engineer)|controls\s+engineer|maintenance\s+engineer|technical\s+purchasing|purchasing|procurement|supply\s+chain|manufacturing|graduate\s+placement)\b",
            re.I,
        ),
    ),
    (
        "software_dev_sre_platform_eng",
        re.compile(
            r"\b(?:android|ios|java|kotlin|c#|golang|rust|ruby|php|frontend|front[\s-]*end|backend|back[\s-]*end|full[\s-]*stack|software\s+(?:engineer|developer)|site\s+reliability\s+engineer|\bsre\b|devops\s+engineer|devx|ai\s+systems\s+engineer|solutions?\s+engineer|partner\s+solution\s+engineer|engineering\s+manager|platform\s+engineer)\b",
            re.I,
        ),
    ),
    (
        "security_engineer",
        re.compile(
            r"\b(?:(?:information\s+)?security|cyber(?:[\s-]*security)?|infosec|application\s+security|"
            r"cloud\s+security|product\s+security|platform\s+security|network\s+security)\s+engineer\b",
            re.I,
        ),
    ),
]


def detect_out_of_scope(title: str, description: str = "") -> str | None:
    """Return an out-of-scope category code if the title is clearly outside Alex's target role families."""
    t = (title or "").replace("\u202f", " ").replace("\u00a0", " ").strip()
    t_low = t.lower()
    if not t_low:
        return None

    if is_aftermarket_iam(t, description):
        return "aftermarket_iam_collision"

    for code, pat in _OUT_OF_SCOPE_PATTERNS:
        if pat.search(t):
            if code == "security_engineer" and re.search(
                r"\b(analyst|governance|auditor|assurance|grc)\b", t_low
            ):
                continue
            return code

    # Compliance advisory / oversight / DPO unless explicitly cyber/security/IT compliance
    if re.search(
        r"\b(?:compliance\s+(?:advisory|oversight|monitoring|officer|manager)|regulatory\s+compliance|data\s+protection\s+officer)\b",
        t_low,
    ) and not re.search(
        r"\b(?:cyber|infosec|information\s+security|it\s+compliance|it\s+security|security)\b", t_low
    ):
        return "non_it_compliance"

    # Trainer / training roles outside IT / cyber
    if re.search(
        r"\b(?:trainer|training\s+engineer|centre\s+based\s+training|mobile\s+training)\b", t_low
    ) and not re.search(r"\b(?:it|cyber|security|cloud|software|iam|identity|digital)\b", t_low):
        return "non_it_trainer"

    return None


def normalise_title(title: str) -> str:
    """Normalise a job title for deduplication and matching."""
    if not title:
        return ""
    s = title.lower().replace("\u00a0", " ").replace("\u202f", " ")
    s = s.replace("\u2014", " ").replace("\u2013", " ")
    # Remove bracketed ref numbers or work patterns e.g. (R0001234), (12 Month FTC, Vacancy 100)
    s = re.sub(
        r"\([^)]*(?:ref|vacancy|job|ftc|month|contract|ir35|r\d{4,}|seo|heo|grade|\d{4,})[^)]*\)", " ", s
    )
    s = re.sub(r"\[[^\]]*\]", " ", s)
    # Expand common IAM abbreviations (skip IAM expansion for Independent Aftermarket automotive roles)
    replacements = [
        (r"\biga\b", "identity governance and administration"),
        (r"\bpam\b", "privileged access management"),
        (r"\bba\b", "business analyst"),
        (r"\b2nd[\s-]*line\b", "second line"),
        (r"\binfosec\b", "information security"),
        (r"\bcybersec\b", "cyber security"),
        (r"\bapp\b", "application"),
        (r"\bapps\b", "applications"),
        (r"\badmin\b", "administrator"),
        (r"\bsnr\b", "senior"),
        (r"\bjnr\b", "junior"),
    ]
    if "aftermarket" not in s:
        replacements.insert(0, (r"\biam\b", "identity and access management"))
    for pat, repl in replacements:
        s = re.sub(pat, repl, s)
    # Remove punctuation
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    # Strip trailing ref digits
    s = re.sub(r"\b[a-z]?\d{4,}\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalise_company(company: str) -> str:
    """Normalise employer/agency names for deduplication."""
    if not company:
        return ""
    s = company.lower().replace("\u00a0", " ").replace("\u202f", " ").strip()
    s = s.replace("\u2014", " ").replace("\u2013", " ")
    # Strip "via X" or "(agency)" suffixes
    s = re.sub(r"\bvia\s+.*$", " ", s)
    s = re.sub(r"\((?:agency|recruiter|recruitment|direct|uk|group|ltd|limited)\)", " ", s)
    s = re.sub(
        r"\b(limited|ltd|plc|llp|inc|corp|corporation|group|holdings|uk|recruitment|recruiting|staffing|solutions|consulting|partners|services)\b",
        " ",
        s,
    )
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    out = re.sub(r"\s+", " ", s).strip()
    # Common UK employer aliases so reposts under a longer trading name still dedupe.
    aliases = {
        "co op": "co operative",
        "co operative bank": "co operative",
        "hmrc": "hm revenue customs",
        "dvla": "driver vehicle licensing agency",
        "ons": "office national statistics",
        "tfw": "transport wales",
        "bcbc": "riverdale council",
        "moj": "ministry justice",
        "dwp": "department work pensions",
    }
    if out.startswith("the "):
        out = out[4:]
    return aliases.get(out, out)


_EMPLOYER_SPLIT_RE = re.compile(
    r"\s*(?:[()/|,;]|\bt/a\b|\btrading as\b|\baka\b)\s*",
    flags=re.I,
)
_EMPLOYER_MATCH_THRESHOLD = 82.0


def employer_aliases(company: str) -> tuple[str, ...]:
    """Normalised employer names, including parenthetical or trading-name parts.

    'North Quay Payments (North Quay Group)' yields both the combined name and the
    separate North Quay Payments and Valsoft aliases so either spelling still matches.
    """
    raw = (company or "").strip()
    if not raw:
        return ()
    aliases: list[str] = []
    seen: set[str] = set()
    for candidate in (raw, *_EMPLOYER_SPLIT_RE.split(raw)):
        norm = normalise_company(candidate)
        if norm and norm not in seen:
            seen.add(norm)
            aliases.append(norm)
    return tuple(aliases)


def employers_match(left: str, right: str) -> bool:
    """Return True when two employer strings refer to the same organisation.

    Recruiter names such as 'Example Recruitment' do not match a client employer
    such as 'North Quay Payments (North Quay Group)' or 'North Quay Group'.
    """
    left_aliases = employer_aliases(left)
    right_aliases = employer_aliases(right)
    if not left_aliases or not right_aliases:
        return False
    for a in left_aliases:
        for b in right_aliases:
            if a == b:
                return True
            shorter = a if len(a) <= len(b) else b
            if len(shorter) < 4:
                continue
            if float(fuzz.token_set_ratio(a, b)) >= _EMPLOYER_MATCH_THRESHOLD:
                return True
    return False


def normalise_location(location: str) -> str:
    if not location:
        return ""
    s = (
        location.lower()
        .replace("\u00a0", " ")
        .replace("\u202f", " ")
        .replace("\u2014", " ")
        .replace("\u2013", " ")
    )
    s = re.sub(r"[^a-z0-9\s,]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def detect_work_mode(location: str, description: str = "") -> str:
    """Classify work mode: remote, hybrid, onsite, or unknown."""
    loc = (location or "").lower()
    desc = (description or "").lower()[:1500]
    combined = f"{loc} {desc}"

    if re.search(
        r"\b(fully remote|100% remote|remote uk|remote \(uk\)|home[\s-]*based|work from home)\b", loc
    ):
        return "remote"
    if "hybrid" in loc or re.search(
        r"\b\d\s*days?\s*(?:/|per\s+)?(?:week|wk|month|in office|onsite|on-site)\b", loc
    ):
        return "hybrid"
    if re.search(r"\b(on[\s-]*site|onsite|office[\s-]*based|in[\s-]*office)\b", loc):
        return "onsite"
    if "remote" in loc:
        return "remote"

    if "hybrid" in combined:
        return "hybrid"
    if re.search(r"\b(fully remote|100% remote|remote[\s-]*first|work from home)\b", combined):
        return "remote"
    if re.search(r"\b(on[\s-]*site|onsite|5 days a week in the office|office[\s-]*based)\b", combined):
        return "onsite"
    return "unknown"


def normalise_source_board(applied_via: str) -> str:
    """Map free-text applied_via into clean canonical source board names."""
    if not applied_via:
        return "other"
    low = applied_via.lower().strip()
    if "linkedin" in low:
        return "linkedin"
    if "civil service" in low:
        return "civil_service_jobs"
    if "reed" in low:
        return "reed"
    if "totaljobs" in low:
        return "totaljobs"
    if "indeed" in low:
        return "indeed"
    if "adzuna" in low:
        return "adzuna"
    if "workday" in low:
        return "workday"
    if "greenhouse" in low:
        return "greenhouse"
    if "lever" in low:
        return "lever"
    if "ashby" in low:
        return "ashby"
    if "smartrecruiters" in low:
        return "smartrecruiters"
    if "nhs" in low or "trac" in low:
        return "nhs_jobs"
    if any(
        k in low
        for k in (
            "hays",
            "michael page",
            "robert half",
            "hamilton-barnes",
            "agency",
            "recruiter",
            "cv-library",
            "cwjobs",
            "jobserve",
            "technojobs",
            "reed.co.uk",
        )
    ):
        return "agency"
    if any(
        k in low
        for k in (
            "careers",
            "direct",
            "eploy",
            "pinpoint",
            "workable",
            "bamboohr",
            "jobtrain",
            "teamtailor",
            "gov.uk",
            "wales",
            "co.uk",
            ".com",
            "portal",
            "site",
        )
    ):
        return "company_site"
    return "other"


_DIRECT_ATS_TOKENS = ("greenhouse", "lever", "ashby", "smartrecruiters")
_DIRECT_ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com")
_ACCOUNT_NEEDED_TOKENS = (
    "linkedin",
    "indeed",
    "reed",
    "totaljobs",
    "civil service",
    "civil_service",
    "workday",
    "nhs",
    "cv-library",
    "cwjobs",
)


def classify_apply_path(source: str, url: str = "") -> str:
    """Classify how a lead is applied for: direct ATS form, account-needed board, or other."""
    src = (source or "").strip().lower()
    href = (url or "").strip().lower()
    if src.startswith("ats:") or any(tok in src for tok in _DIRECT_ATS_TOKENS):
        return "direct_ats"
    if any(host in href for host in _DIRECT_ATS_HOSTS):
        return "direct_ats"
    if any(tok in src or tok in href for tok in _ACCOUNT_NEEDED_TOKENS):
        return "account_needed"
    return "other"


def classify_role_family(title: str, description: str = "") -> str:
    """Classify a job into one of Alex's target role families primarily from the TITLE.

    Description keywords never promote an unrelated title into iam_governance or cyber_ai_governance.
    """
    t = (title or "").lower().replace("\u00a0", " ").replace("\u202f", " ")
    if not t.strip():
        return "other"

    # Reject automotive "Independent Aftermarket (IAM)" collision immediately
    if is_aftermarket_iam(title, description):
        return "other"

    # Clearly out-of-scope titles stay 'other' (except specific IAM roles where seniority is flagged separately)
    oos = detect_out_of_scope(title, description)
    if oos is not None and not re.search(
        r"\b(iam|identity|iga|access governance|identity governance|sailpoint)\b", t
    ):
        return "other"

    # 1. IAM Governance / Consultant / Analyst (title-based)
    if re.search(r"\b(iam|identity|iga|access governance|identity governance|sailpoint|entitlement)\b", t):
        if re.search(r"\b(engineer|developer|architect|devops|platform)\b", t) and not re.search(
            r"\b(analyst|consultant|governance|administrator|operations)\b", t
        ):
            return "iam_engineer_bridge"
        return "iam_governance"

    # 2. Access Administration / User Access / PAM (title-based)
    if re.search(
        r"\b(access admin|access administration|access control|user access|privileged access|pam|joiner|rbac|active directory|entra)\b",
        t,
    ):
        return "access_admin"

    # 3. Cyber & AI Security Governance / Audit / Assurance (requires explicit cyber/security/infosec/GRC/AI-gov cue in TITLE)
    if re.search(
        r"\b(cyber|cybersecurity|infosec|information security|information assurance|security|grc|ict risk|it risk|it compliance|ai governance|ai auditor|ai safety)\b",
        t,
    ):
        return "cyber_ai_governance"

    # 4. Business / Systems / Data Analyst (title-based)
    if re.search(
        r"\b(business analyst|systems analyst|it analyst|process analyst|functional analyst|data analyst|requirements analyst|registry officer|systems officer)\b",
        t,
    ):
        return "business_systems_analyst"

    # 5. Application Support / 2nd-Line Support / Service Desk (title-based)
    if re.search(
        r"\b(application support|2nd line|second line|service desk|servicedesk|it support|support analyst|support specialist|support technician|technical support|end user support|product support|erp support|anaplan support|support advisor|support engineer|techops)\b",
        t,
    ):
        return "app_support_2nd_line"

    # 6. Project Support / PMO / Coordinator (title-based)
    if re.search(
        r"\b(project support|project officer|project administrator|project coordinator|pmo|delivery support)\b",
        t,
    ):
        return "project_support"

    # 7. General IT / Systems / Infrastructure / Tech Operations (title-based, no promotion to iam_governance)
    if re.search(
        r"\b(it\s+(?:support|analyst|specialist|officer|technician|administrator|consultant|platforms|operations|trainer)|systems\s+(?:administrator|specialist|engineer|officer)|infrastructure\s+support|service\s+delivery|application\s+specialist|cloud\s+support)\b",
        t,
    ):
        return "general_it"

    return "other"


def extract_first_url(text: str) -> str:
    """Extract the first http(s) URL found in a notes field."""
    if not text:
        return ""
    m = re.search(r"https?://[^\s<>\"'\)\]]+", text)
    if not m:
        return ""
    return m.group(0).rstrip(".,;:")


_UK_LOCATION_MARKERS: tuple[str, ...] = (
    "uk",
    "u.k.",
    "united kingdom",
    "great britain",
    "england",
    "wales",
    "scotland",
    "northern ireland",
    "london",
    "cardiff",
    "riverdale",
    "bristol",
    "swansea",
    "manchester",
    "birmingham",
    "leeds",
    "edinburgh",
    "glasgow",
    "belfast",
    "reading",
    "cambridge",
    "oxford",
    "bath",
    "exeter",
    "sheffield",
    "liverpool",
    "newcastle",
    "nottingham",
    "worcester",
    "gloucester",
    "cheltenham",
    "south wales",
    "pontypridd",
    "pencoed",
    "talbot green",
    "milton keynes",
    "southampton",
    "brighton",
    "coventry",
    "leicester",
    "derby",
    "denham",
    "glenrothes",
    "fife",
    "wakefield",
    "cwmbran",
    "neath",
    "caerphilly",
    "barry",
    "penarth",
    "filton",
)

_NON_UK_LOCATION_MARKERS: tuple[str, ...] = (
    # North America
    "united states",
    "usa",
    "u.s.",
    "u.s.a.",
    "north america",
    "new york",
    "san francisco",
    "los angeles",
    "seattle",
    "austin",
    "chicago",
    "boston",
    "atlanta",
    "denver",
    "miami",
    "dallas",
    "houston",
    "washington",
    "philadelphia",
    "phoenix",
    "san diego",
    "raleigh",
    "charlotte",
    "minneapolis",
    "detroit",
    "portland",
    "california",
    "texas",
    "michigan",
    "florida",
    "illinois",
    "virginia",
    "massachusetts",
    "colorado",
    "georgia",
    "ohio",
    "north carolina",
    "new jersey",
    "pennsylvania",
    "arizona",
    "canada",
    "toronto",
    "vancouver",
    "montreal",
    "ottawa",
    "calgary",
    "mexico",
    "mexico city",
    "guadalajara",
    # Central, Eastern & Southern Europe
    "serbia",
    "belgrade",
    "novi sad",
    "nis",
    "bulgaria",
    "sofia",
    "plovdiv",
    "varna",
    "croatia",
    "zagreb",
    "split",
    "hungary",
    "budapest",
    "czechia",
    "czech republic",
    "czech",
    "prague",
    "brno",
    "poland",
    "warsaw",
    "krakow",
    "kraków",
    "wroclaw",
    "gdansk",
    "poznan",
    "portugal",
    "lisbon",
    "porto",
    "greece",
    "athens",
    "thessaloniki",
    "turkey",
    "turkiye",
    "türkiye",
    "istanbul",
    "ankara",
    "izmir",
    "romania",
    "bucharest",
    "cluj",
    "timisoara",
    "iasi",
    "slovakia",
    "bratislava",
    "slovenia",
    "ljubljana",
    "ukraine",
    "kyiv",
    "lviv",
    "estonia",
    "tallinn",
    "latvia",
    "riga",
    "lithuania",
    "vilnius",
    "cyprus",
    "nicosia",
    "limassol",
    "malta",
    "bosnia",
    "montenegro",
    "albania",
    "north macedonia",
    "moldova",
    # Western & Northern Europe (non-UK)
    "germany",
    "berlin",
    "munich",
    "frankfurt",
    "hamburg",
    "cologne",
    "stuttgart",
    "dusseldorf",
    "france",
    "paris",
    "lyon",
    "marseille",
    "toulouse",
    "nantes",
    "netherlands",
    "amsterdam",
    "rotterdam",
    "utrecht",
    "eindhoven",
    "spain",
    "madrid",
    "barcelona",
    "valencia",
    "seville",
    "malaga",
    "italy",
    "milan",
    "rome",
    "turin",
    "bologna",
    "switzerland",
    "zurich",
    "geneva",
    "basel",
    "austria",
    "vienna",
    "graz",
    "belgium",
    "brussels",
    "antwerp",
    "ghent",
    "luxembourg",
    "ireland",
    "dublin",
    "cork",
    "galway",
    "denmark",
    "copenhagen",
    "aarhus",
    "sweden",
    "stockholm",
    "gothenburg",
    "malmo",
    "norway",
    "oslo",
    "bergen",
    "finland",
    "helsinki",
    "tampere",
    "iceland",
    "reykjavik",
    # Asia-Pacific, Middle East, Africa, Latin America
    "india",
    "bangalore",
    "bengaluru",
    "hyderabad",
    "pune",
    "mumbai",
    "delhi",
    "gurgaon",
    "gurugram",
    "noida",
    "chennai",
    "singapore",
    "hong kong",
    "japan",
    "tokyo",
    "osaka",
    "south korea",
    "seoul",
    "china",
    "beijing",
    "shanghai",
    "shenzhen",
    "taiwan",
    "taipei",
    "australia",
    "sydney",
    "melbourne",
    "brisbane",
    "perth",
    "new zealand",
    "auckland",
    "philippines",
    "manila",
    "vietnam",
    "ho chi minh",
    "hanoi",
    "indonesia",
    "jakarta",
    "malaysia",
    "kuala lumpur",
    "thailand",
    "bangkok",
    "israel",
    "tel aviv",
    "uae",
    "united arab emirates",
    "dubai",
    "abu dhabi",
    "saudi arabia",
    "riyadh",
    "qatar",
    "doha",
    "south africa",
    "cape town",
    "johannesburg",
    "nigeria",
    "lagos",
    "kenya",
    "nairobi",
    "egypt",
    "cairo",
    "morocco",
    "brazil",
    "sao paulo",
    "rio de janeiro",
    "argentina",
    "buenos aires",
    "colombia",
    "bogota",
    "chile",
    "santiago",
    "peru",
    "lima",
    "costa rica",
    "san jose",
    "panama",
    "guatemala",
    "ecuador",
    "uruguay",
    "paraguay",
    "bolivia",
    "emea",
    "apac",
    "latam",
    "amer",
    "americas",
    "worldwide",
    "anywhere",
    "global",
    "world wide",
    "world-wide",
    "oceania",
)


def is_uk_location(location: str, country_code: str = "", description: str = "") -> bool:
    """Determine whether a job posting is UK-based or Remote UK.

    - Multi-location strings containing a UK hub (e.g. 'Barcelona; Cardiff, London or Remote (UK)') return True.
    - 'York' matches UK ONLY when not preceded by 'New ' (so 'New York, New York' returns False).
    - Explicit non-UK countries/cities (e.g. 'Serbia', 'New York, New York') are trusted and return False.
    """
    cc = (country_code or "").strip().lower()
    if cc in ("gb", "uk", "united kingdom"):
        return True
    if cc and cc not in ("", "gb", "uk", "united kingdom"):
        return False

    loc = (location or "").replace("\u00a0", " ").replace("\u202f", " ").lower().strip()
    if not loc:
        return False  # Unknown location is not treated as UK

    # 1. Check UK markers first so multi-location roles like "Barcelona; Cardiff, London or Remote (UK)" pass.
    for m in _UK_LOCATION_MARKERS:
        if re.search(rf"\b{re.escape(m)}\b", loc):
            return True
    # Special-case 'gb' as a standalone country token (e.g. "Worcester, England, GB" or "Hybrid, GB")
    if re.search(r"(?:^|[,\s(])gb(?:$|[,\s)])", loc):
        return True
    # Special-case 'york' ONLY when NOT preceded by 'new '
    if re.search(r"(?<!new\s)\byork\b", loc):
        return True
    # Special-case 'newport' (South Wales) unless paired with US markers like 'beach' or US state codes
    if re.search(r"\bnewport\b", loc) and not re.search(
        r"\bnewport\s+beach\b|,\s*(?:ca|ri|va|ky|or|nh|vt)\b|\busa\b", loc
    ):
        return True

    # 2. Check explicit non-UK countries and cities (trust location even if company boilerplate mentions London)
    for m in _NON_UK_LOCATION_MARKERS:
        if re.search(rf"\b{re.escape(m)}\b", loc):
            return False

    # US state abbreviations like ", CA", ", NY", ", TX", ", MA", ", GA"
    if re.search(
        r",\s*(?:al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy)\b",
        loc,
    ):
        return False

    # Standalone "US" country token (avoid matching English word "us")
    if re.search(r"(?:^|[,;(/-]\s*)us(?:$|\s*[,;)/-])", loc):
        return False

    # 3. Generic "Remote" without country -> check description for UK vs US/non-UK clues
    if "remote" in loc and description:
        desc_low = description.lower()[:2500]
        if any(
            k in desc_low
            for k in ("united kingdom", "uk-based", "based in the uk", "right to work in the uk", "£", "gbp")
        ):
            return True
        if any(k in desc_low for k in ("401(k)", "401k", "united states", "us-based", "us citizens")):
            return False

    return False
