"""Shared UK and Wales aware location scopes for the ATS board puller and public feed puller.

Scopes (selectable in the UI):
- uk_remote (default): UK, Wales, Bristol, UK hubs, Remote UK, EMEA, Europe and Worldwide remote roles
- south_wales_bristol: South Wales, Bristol and Bath area roles, plus remote UK / EMEA / worldwide roles
- uk_only: roles that name the UK or a UK town or nation, plus UK or worldwide remote roles
- emea_remote: remote roles open to the UK, EMEA, Europe or worldwide, plus any UK based role
- anywhere: no location filter

US-only, North America-only and APAC-only roles are filtered out unless anywhere is chosen.
"""

from __future__ import annotations

import re

LOCATION_SCOPE_CHOICES: tuple[tuple[str, str], ...] = (
    ("uk_remote", "UK and Remote (UK, Wales, Bristol, UK hubs, Remote UK / EMEA / Worldwide)"),
    ("south_wales_bristol", "South Wales and Bristol (plus remote UK)"),
    ("uk_only", "UK only (UK based or UK remote)"),
    ("emea_remote", "EMEA / Europe Remote (plus UK)"),
    ("anywhere", "Anywhere / Global"),
)
DEFAULT_LOCATION_SCOPE = "uk_remote"

_ALIASES = {
    "uk_emea_remote": "uk_remote",
    "uk": "uk_only",
    "remote_uk": "uk_remote",
    "emea": "emea_remote",
    "global": "anywhere",
    "all": "anywhere",
    "": DEFAULT_LOCATION_SCOPE,
}

SOUTH_WALES_BRISTOL_TERMS: tuple[str, ...] = (
    "riverdale",
    "pen-y-bont",
    "cardiff",
    "caerdydd",
    "swansea",
    "abertawe",
    "newport",
    "casnewydd",
    "wales",
    "cymru",
    "south wales",
    "de cymru",
    "valleys",
    "neath",
    "port talbot",
    "pontypridd",
    "merthyr",
    "llanelli",
    "cwmbran",
    "bristol",
    "bath",
    "cheltenham",
    "gloucester",
)
UK_HUB_TERMS: tuple[str, ...] = ("london", "manchester", "birmingham")
OTHER_UK_TERMS: tuple[str, ...] = (
    "edinburgh",
    "glasgow",
    "leeds",
    "belfast",
    "reading",
    "cambridge",
    "oxford",
    "liverpool",
    "sheffield",
    "nottingham",
    "newcastle",
    "york",
    "leicester",
    "coventry",
    "milton keynes",
    "southampton",
    "portsmouth",
    "exeter",
    "york",
    "aberdeen",
    "dundee",
    "norwich",
    "brighton",
    "swindon",
)
UK_NATION_TERMS: tuple[str, ...] = (
    "uk",
    "u.k.",
    "united kingdom",
    "great britain",
    "britain",
    "gb",
    "england",
    "scotland",
    "northern ireland",
)
EUROPE_TERMS: tuple[str, ...] = (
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
WORLDWIDE_TERMS: tuple[str, ...] = ("worldwide", "anywhere", "global", "world wide", "world-wide")
REMOTE_TERMS: tuple[str, ...] = ("remote", "work from home", "wfh", "distributed", "home based", "home-based")
OTHER_REGION_TERMS: tuple[str, ...] = (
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
    "costa rica",
)

# UK outward postcode districts, e.g. XX1, BS1, SW1A.
# Places that contain a UK place name but are elsewhere.
_NOT_UK_PLACES_RE = re.compile(
    r"\b(?:new york|york,?\s+(?:pa|us|usa|united states)|london,?\s+(?:ontario|canada)|birmingham,?\s+(?:al|alabama|us|usa)"
    r"|paris,?\s+texas)\b",
    re.I,
)
_POSTCODE_RE = re.compile(
    r"\b(?:cf|sa|np|ld|ll|bs|ba|gl|sn|sw|se|ec|wc|nw|w|e|n|m|b|ls|eh|g|bt)\d{1,2}[a-z]?\b", re.I
)


def _word_re(terms: tuple[str, ...]) -> re.Pattern[str]:
    parts = sorted({re.escape(t) for t in terms}, key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(parts) + r")(?![a-z0-9])", re.I)


_SWB_RE = _word_re(SOUTH_WALES_BRISTOL_TERMS)
_UK_RE = _word_re(SOUTH_WALES_BRISTOL_TERMS + UK_HUB_TERMS + OTHER_UK_TERMS + UK_NATION_TERMS)
_EU_RE = _word_re(EUROPE_TERMS)
_WORLD_RE = _word_re(WORLDWIDE_TERMS)
_REMOTE_RE = _word_re(REMOTE_TERMS)
_OTHER_RE = _word_re(OTHER_REGION_TERMS)


def normalise_location_scope(value: str | None, default: str = DEFAULT_LOCATION_SCOPE) -> str:
    if value is None:
        return default
    v = str(value).strip().lower().replace("-", "_").replace(" ", "_").replace("/", "_")
    v = _ALIASES.get(v, v)
    return v if v in {c[0] for c in LOCATION_SCOPE_CHOICES} else default


def classify_location(text: str, remote: bool = False) -> dict[str, bool]:
    t = text or ""
    cleaned = _NOT_UK_PLACES_RE.sub(" ", t)
    uk = bool(_UK_RE.search(cleaned) or _POSTCODE_RE.search(cleaned))
    return {
        "uk": uk,
        "south_wales_bristol": bool(_SWB_RE.search(t) or re.search(r"\b(?:cf|sa|np|bs|ba|gl)\d", t, re.I)),
        "europe": bool(_EU_RE.search(t)),
        "worldwide": bool(_WORLD_RE.search(t)),
        "remote": remote or bool(_REMOTE_RE.search(t)),
        "other_region": bool(_OTHER_RE.search(t)),
        "blank": not t.strip(),
    }


def location_in_scope(
    locations: list[str] | str, remote: bool = False, scope: str = DEFAULT_LOCATION_SCOPE
) -> bool:
    """Return True when a posting's location(s) suit the chosen scope."""
    scope = normalise_location_scope(scope)
    if scope == "anywhere":
        return True
    text = locations if isinstance(locations, str) else " ; ".join(str(x) for x in locations if x)
    c = classify_location(text, remote)
    open_remote = c["remote"] and not c["other_region"]
    if scope == "uk_remote":
        if c["uk"] or c["europe"] or c["worldwide"]:
            return True
        return open_remote or c["blank"]
    if scope == "south_wales_bristol":
        if c["south_wales_bristol"] or c["worldwide"]:
            return True
        if (
            c["remote"]
            and not c["other_region"]
            and (c["uk"] or c["europe"] or not _names_other_uk_only(text))
        ):
            return True
        return c["blank"] and c["remote"]
    if scope == "uk_only":
        if c["uk"]:
            return True
        return bool(c["remote"] and (c["worldwide"] or (not c["other_region"] and not c["europe"])))
    if scope == "emea_remote":
        if c["uk"] or c["europe"] or c["worldwide"]:
            return True
        return open_remote
    return True


def _names_other_uk_only(text: str) -> bool:
    """True when the text names a UK place outside South Wales and Bristol (for example London office)."""
    return bool(_word_re(UK_HUB_TERMS + OTHER_UK_TERMS).search(text or ""))


__all__ = [
    "DEFAULT_LOCATION_SCOPE",
    "LOCATION_SCOPE_CHOICES",
    "classify_location",
    "location_in_scope",
    "normalise_location_scope",
]
