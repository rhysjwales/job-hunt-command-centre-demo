"""Strictly read-only Gmail API v1 connector (scans BOTH read and unread messages).

SAFETY BOUNDARY:
- Scope is strictly https://www.googleapis.com/auth/gmail.readonly.
- ONLY users.messages.list (GET /users/me/messages) and users.messages.get (GET /users/me/messages/{id}?format=raw)
  are allowed.
- This module NEVER calls modify, trash, untrash, delete, batchDelete, batchModify, send, drafts, or labels.
- Applications are NEVER modified automatically; all matched outcomes are staged as pending proposals.
"""

from __future__ import annotations

import base64
import re
import sqlite3
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.collectors.email_parser import (
    ingest_parsed_email,
    match_email_to_application,
    parse_eml_bytes,
)
from app.config import Settings, get_settings
from app.integrations.google_auth import GMAIL_READONLY, get_bearer_token

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
ALLOWED_GMAIL_OPERATIONS: tuple[str, ...] = ("users.messages.list", "users.messages.get")
FORBIDDEN_GMAIL_SEGMENTS: tuple[str, ...] = (
    "modify",
    "trash",
    "untrash",
    "delete",
    "batchdelete",
    "batchmodify",
    "send",
    "drafts",
    "labels",
    "import",
    "insert",
    "settings",
    "watch",
    "stop",
)

_ALLOWED_PATH_RE = re.compile(r"^users/me/messages(?:/[A-Za-z0-9_-]+)?$")


def assert_readonly_gmail_request(method: str, relative_path: str) -> None:
    """Enforce at runtime that only read-only GET users.messages.list and users.messages.get are called."""
    clean_method = method.strip().upper()
    if clean_method != "GET":
        raise PermissionError(
            f"Gmail connector is strictly read-only; HTTP method '{clean_method}' is forbidden."
        )
    clean_path = relative_path.strip().lstrip("/")
    lowered = clean_path.lower()
    for bad in FORBIDDEN_GMAIL_SEGMENTS:
        if bad in lowered.split("/"):
            raise PermissionError(f"Forbidden Gmail endpoint segment '{bad}' in path '{clean_path}'.")
    if not _ALLOWED_PATH_RE.match(clean_path):
        raise PermissionError(
            f"Gmail path '{clean_path}' is outside the allowed read-only endpoints "
            "(users/me/messages and users/me/messages/{id})."
        )


class GmailClient(Protocol):
    """Minimal read-only Gmail API v1 client protocol (list and raw get only)."""

    def list_messages(
        self,
        query: str,
        max_results: int = 100,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        """Call users.messages.list (read-only)."""
        ...

    def get_message_raw(self, message_id: str) -> dict[str, Any]:
        """Call users.messages.get with format=raw (read-only)."""
        ...


class HttpGmailClient:
    """Read-only Gmail API v1 client over httpx using strictly gmail.readonly bearer tokens."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._http_client = http_client

    def _get(self, relative_path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert_readonly_gmail_request("GET", relative_path)
        token = get_bearer_token([GMAIL_READONLY], settings=self.settings)
        url = f"{GMAIL_API_BASE}/{relative_path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {token}"}
        own = self._http_client is None
        client = self._http_client or httpx.Client(timeout=20.0)
        try:
            resp = client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        finally:
            if own:
                client.close()

    def list_messages(
        self,
        query: str,
        max_results: int = 100,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "q": query,
            "maxResults": max(1, min(500, int(max_results))),
        }
        if page_token:
            params["pageToken"] = page_token
        return self._get("users/me/messages", params=params)

    def get_message_raw(self, message_id: str) -> dict[str, Any]:
        safe_id = quote(message_id.strip(), safe="")
        return self._get(f"users/me/messages/{safe_id}", params={"format": "raw"})


def validate_gmail_query(query: str) -> str:
    """Validate that a Gmail search query scans both read and unread mail (never filters to is:unread)."""
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("Gmail search query must not be empty.")
    if re.search(r"\bis\s*:\s*unread\b", cleaned, flags=re.I) or re.search(
        r"-is\s*:\s*read\b", cleaned, flags=re.I
    ):
        raise ValueError(
            "Invalid GMAIL_QUERY: filtering by 'is:unread' (or '-is:read') is rejected. "
            "Gmail sync must scan both read and unread messages."
        )
    return cleaned


def build_gmail_query(settings: Settings | None = None) -> str:
    """Return the validated Gmail query, defaulting to a lookback window covering both read and unread mail."""
    s = settings or get_settings()
    if s.gmail_query.strip():
        return validate_gmail_query(s.gmail_query)
    days = max(1, int(s.gmail_lookback_days))
    default_query = (
        f"newer_than:{days}d (in:inbox OR in:sent OR category:updates OR category:primary) -in:chats"
    )
    return validate_gmail_query(default_query)


def decode_gmail_raw(raw_b64url: str) -> bytes:
    """Decode Gmail API base64url 'raw' message string into RFC-822 bytes."""
    cleaned = (raw_b64url or "").strip()
    if not cleaned:
        return b""
    padded = cleaned + "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def sync_gmail_messages(
    conn: sqlite3.Connection,
    client: GmailClient | None = None,
    settings: Settings | None = None,
    *,
    resolve_redirects: bool = False,
) -> dict[str, Any]:
    """Read-only Gmail sync scanning both read and unread messages, staging proposals for human review.

    Never modifies Gmail messages, never modifies applications automatically.
    """
    s = settings or get_settings()
    query = build_gmail_query(s)
    max_messages = max(1, int(s.gmail_max_messages))
    gmail_client = client or HttpGmailClient(settings=s)
    conn.commit()

    scanned = 0
    read_count = 0
    unread_count = 0
    new_proposals = 0
    duplicates_skipped = 0
    duplicate_thread = 0
    jobs_added = 0
    pages_fetched = 0

    page_token: str | None = None
    message_stubs: list[dict[str, Any]] = []

    while len(message_stubs) < max_messages:
        remaining = max_messages - len(message_stubs)
        batch_size = min(100, remaining)
        page = gmail_client.list_messages(query=query, max_results=batch_size, page_token=page_token)
        pages_fetched += 1
        msgs = page.get("messages") or []
        if isinstance(msgs, list):
            for stub in msgs:
                if isinstance(stub, dict) and stub.get("id"):
                    message_stubs.append(stub)
                    if len(message_stubs) >= max_messages:
                        break
        next_tok = page.get("nextPageToken")
        if not next_tok or not isinstance(next_tok, str):
            break
        page_token = next_tok

    for stub in message_stubs:
        gmail_id = str(stub.get("id") or "").strip()
        if not gmail_id:
            continue
        scanned += 1

        # Early dedup by Gmail message ID before downloading raw payload
        existing = conn.execute(
            "SELECT id, is_unread FROM email_proposals WHERE gmail_message_id = ?",
            (gmail_id,),
        ).fetchone()
        if existing is not None:
            if int(existing["is_unread"]):
                unread_count += 1
            else:
                read_count += 1
            duplicates_skipped += 1
            continue

        conn.commit()
        msg_data = gmail_client.get_message_raw(gmail_id)
        label_ids = [str(x).upper() for x in (msg_data.get("labelIds") or [])]
        is_unread = 1 if "UNREAD" in label_ids else 0
        if is_unread:
            unread_count += 1
        else:
            read_count += 1

        thread_id = str(msg_data.get("threadId") or stub.get("threadId") or "").strip()
        raw_bytes = decode_gmail_raw(str(msg_data.get("raw") or ""))
        if not raw_bytes:
            continue

        parsed = parse_eml_bytes(raw_bytes)
        if parsed.proposal_type == "Other" and not parsed.extracted_jobs:
            # Only ingest 'Other' emails if they match a tracked application
            m_id, _m_lbl, _conf = match_email_to_application(
                conn, parsed.sender, parsed.subject, parsed.snippet
            )
            if m_id is None:
                continue

        res = ingest_parsed_email(
            conn,
            parsed,
            resolve_redirects=resolve_redirects,
            source="gmail",
            gmail_message_id=gmail_id,
            gmail_thread_id=thread_id,
            is_unread=is_unread,
        )
        jobs_added += int(res.get("jobs_added", 0))
        if res.get("duplicate"):
            duplicates_skipped += 1
            if res.get("duplicate_reason") == "duplicate-thread":
                duplicate_thread += 1
        else:
            new_proposals += 1
        conn.commit()

    msg = (
        f"Gmail checked: scanned {scanned} ({read_count} read, {unread_count} unread), "
        f"{new_proposals} new email(s), {duplicates_skipped} duplicate(s) skipped, {jobs_added} job(s) added."
    )
    return {
        "ok": True,
        "status": "ok",
        "query": query,
        "pages_fetched": pages_fetched,
        "scanned": scanned,
        "read": read_count,
        "unread": unread_count,
        "new_proposals": new_proposals,
        "duplicates_skipped": duplicates_skipped,
        "duplicate_thread": duplicate_thread,
        "jobs_added": jobs_added,
        "message": msg,
    }
