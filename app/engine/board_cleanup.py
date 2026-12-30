"""Safe clean-up of bad data on the job board (collected job leads in the local SQLite jobs table).

Every action here only touches the local jobs table. Nothing is written to or deleted from
Google Sheets, and rows in applications are never deleted. Job leads that were moved into an
application stage on the Kanban board (kanban_stage = 'hidden') are treated as protected and
are skipped by bulk and automatic clean-up.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any
from urllib.parse import urlsplit

PUBLIC_FEED_SOURCES = ("arbeitnow", "remotive", "jobicy", "remoteok", "himalayas", "weworkremotely")


def is_ats_board_source(source: Any) -> bool:
    """Leads pulled from company ATS boards are stored with source 'ats:<type>:<slug>'."""
    return str(source or "").strip().lower().startswith("ats:")


CLEANUP_MODES: dict[str, str] = {
    "bad": "Clear bad data (duplicates and incomplete or broken leads)",
    "duplicates": "Clear duplicates",
    "incomplete": "Clear incomplete or broken leads",
    "dismissed": "Clear dismissed or not applying leads",
    "public_feeds": "Clear public feed imports",
    "ats_boards": "Clear company board imports",
}

_PLACEHOLDERS = {
    "",
    "-",
    "--",
    "?",
    "n/a",
    "na",
    "none",
    "null",
    "nil",
    "unknown",
    "unknown employer",
    "unknown company",
    "test",
    "testing",
    "test job",
    "test role",
    "placeholder",
    "tbd",
    "todo",
    "xxx",
    "asdf",
    "lorem ipsum",
    "example",
    "sample",
    "job title",
    "company name",
    "string",
    "undefined",
}

_BROKEN_HOSTS = {"example.com", "www.example.com", "example.org", "localhost", "127.0.0.1"}


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def is_protected(row: sqlite3.Row | dict[str, Any]) -> bool:
    """A lead moved into an application stage on the Kanban board became an application."""
    return str(row["kanban_stage"] or "") == "hidden"


def malformed_reasons(row: sqlite3.Row | dict[str, Any]) -> list[str]:
    """Return reasons why a lead looks malformed, incomplete or broken (empty list if fine)."""
    reasons: list[str] = []
    title = _norm(row["title"])
    company = _norm(row["company"])
    if not title:
        reasons.append("missing role title")
    elif title in _PLACEHOLDERS or title.startswith("test "):
        reasons.append(f"placeholder role title ({row['title']})")
    if not company:
        reasons.append("missing company")
    elif company in _PLACEHOLDERS or company.startswith("test "):
        reasons.append(f"placeholder company ({row['company']})")
    url = str(row["url"] or "").strip()
    if url:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            reasons.append("broken or non-web URL")
        elif (parts.hostname or "").lower() in _BROKEN_HOSTS:
            reasons.append("placeholder URL")
    return reasons


def _dup_keys(row: sqlite3.Row | dict[str, Any]) -> list[str]:
    keys = []
    canon = str(row["canonical_url"] or "").strip() or str(row["url"] or "").strip()
    if canon:
        keys.append("url:" + canon.lower().rstrip("/"))
    comp = str(row["company_norm"] or "").strip()
    title = str(row["title_norm"] or "").strip()
    if comp and title and comp not in _PLACEHOLDERS:
        keys.append(f"ct:{comp}|{title}")
    return keys


def _keep_rank(row: sqlite3.Row | dict[str, Any]) -> tuple[int, int, str, int]:
    """Higher is better: protected first, then fit score, then newest, then highest id."""
    return (
        1 if is_protected(row) else 0,
        int(row["fit_score"] or 0),
        str(row["first_seen"] or ""),
        int(row["id"]),
    )


def _item(row: sqlite3.Row, reason: str) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "title": str(row["title"] or ""),
        "company": str(row["company"] or ""),
        "source": str(row["source"] or ""),
        "user_status": str(row["user_status"] or ""),
        "fit_score": int(row["fit_score"] or 0),
        "reason": reason,
    }


def _all_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM jobs ORDER BY id").fetchall())


def find_duplicates(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """Group leads sharing a URL or the same normalised company and title; keep the best copy."""
    parent: dict[int, int] = {int(r["id"]): int(r["id"]) for r in rows}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    first_for_key: dict[str, int] = {}
    by_id = {int(r["id"]): r for r in rows}
    for r in rows:
        rid = int(r["id"])
        for k in _dup_keys(r):
            if k in first_for_key:
                a, b = find(rid), find(first_for_key[k])
                if a != b:
                    parent[a] = b
            else:
                first_for_key[k] = rid

    groups: dict[int, list[sqlite3.Row]] = {}
    for rid in parent:
        groups.setdefault(find(rid), []).append(by_id[rid])

    out: list[dict[str, Any]] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        keeper = max(members, key=_keep_rank)
        for m in members:
            if int(m["id"]) == int(keeper["id"]) or is_protected(m):
                continue
            out.append(
                _item(m, f"duplicate of #{int(keeper['id'])} ({keeper['company']} - {keeper['title']})")
            )
    out.sort(key=lambda i: int(i["id"]))
    return out


def preview_cleanup(
    conn: sqlite3.Connection,
    mode: str,
    rows: list[sqlite3.Row] | None = None,
) -> dict[str, Any]:
    """List the job leads a clean-up mode would delete, without changing anything."""
    if mode not in CLEANUP_MODES:
        raise ValueError("Unknown clean-up mode")
    rows = rows if rows is not None else _all_jobs(conn)
    protected_skipped = 0
    items: dict[int, dict[str, Any]] = {}

    def add(found: list[dict[str, Any]]) -> None:
        for it in found:
            if it["id"] in items:
                items[it["id"]]["reason"] += "; " + it["reason"]
            else:
                items[it["id"]] = dict(it)

    if mode in ("bad", "incomplete"):
        found = []
        for r in rows:
            reasons = malformed_reasons(r)
            if not reasons:
                continue
            if is_protected(r):
                protected_skipped += 1
                continue
            found.append(_item(r, ", ".join(reasons)))
        add(found)
    if mode in ("bad", "duplicates"):
        add(find_duplicates(rows))
    if mode == "dismissed":
        found = []
        for r in rows:
            if str(r["user_status"]) == "dismissed" or str(r["kanban_stage"] or "") == "not_applying":
                if is_protected(r):
                    protected_skipped += 1
                    continue
                found.append(_item(r, "dismissed or not applying"))
        add(found)
    if mode == "public_feeds":
        found = []
        for r in rows:
            if str(r["source"] or "").lower() in PUBLIC_FEED_SOURCES:
                if is_protected(r):
                    protected_skipped += 1
                    continue
                found.append(_item(r, f"public feed import ({r['source']})"))
        add(found)
    if mode == "ats_boards":
        found = []
        for r in rows:
            if is_ats_board_source(r["source"]):
                if is_protected(r):
                    protected_skipped += 1
                    continue
                found.append(_item(r, f"company ATS board import ({r['source']})"))
        add(found)

    listed = sorted(items.values(), key=lambda i: int(i["id"]))
    return {
        "mode": mode,
        "label": CLEANUP_MODES[mode],
        "count": len(listed),
        "items": listed,
        "protected_skipped": protected_skipped,
        "total_jobs": len(rows),
    }


def cleanup_summary(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Counts for every clean-up mode, for the Clear Bad Data panel."""
    rows = _all_jobs(conn)
    out = []
    for mode, label in CLEANUP_MODES.items():
        p = preview_cleanup(conn, mode, rows=rows)
        out.append({"mode": mode, "label": label, "count": p["count"]})
    return out


def _delete_jobs(conn: sqlite3.Connection, ids: list[int]) -> int:
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({marks})", ids)
    conn.execute(
        f"UPDATE jobs SET dedupe_match_id = NULL, dedupe_match_label = '' WHERE dedupe_match_id IN ({marks})",
        ids,
    )
    return int(cur.rowcount or 0)


def apply_cleanup(conn: sqlite3.Connection, mode: str) -> dict[str, Any]:
    """Delete the leads found by preview_cleanup (local SQLite only)."""
    preview = preview_cleanup(conn, mode)
    deleted = _delete_jobs(conn, [int(i["id"]) for i in preview["items"]])
    apps = int(conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0])
    return {"ok": True, "mode": mode, "deleted": deleted, "applications_total": apps, "preview": preview}


def delete_job_leads(conn: sqlite3.Connection, ids: list[int]) -> dict[str, Any]:
    """Delete explicitly selected job leads. Leads linked to an application stage are skipped."""
    wanted = sorted({int(i) for i in ids})
    if not wanted:
        return {"ok": True, "deleted": 0, "skipped_protected": 0, "missing": 0}
    marks = ",".join("?" for _ in wanted)
    rows = conn.execute(f"SELECT id, kanban_stage FROM jobs WHERE id IN ({marks})", wanted).fetchall()
    deletable = [int(r["id"]) for r in rows if not is_protected(r)]
    skipped = len(rows) - len(deletable)
    deleted = _delete_jobs(conn, deletable)
    return {
        "ok": True,
        "deleted": deleted,
        "skipped_protected": skipped,
        "missing": len(wanted) - len(rows),
    }
