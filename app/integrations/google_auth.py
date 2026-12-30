"""Shared Google OAuth2 and service-account helper (lazy imports, read-only scopes by default)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import webbrowser
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from app.config import Settings, get_settings

SHEETS_READONLY = "https://www.googleapis.com/auth/spreadsheets.readonly"
SHEETS_WRITE = "https://www.googleapis.com/auth/spreadsheets"
GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"


class GoogleAuthError(RuntimeError):
    """Raised when Google authentication dependencies, credentials, or tokens are missing or invalid."""


def scopes_for_services(
    services: Sequence[str],
    allow_sheets_writeback: bool = False,
) -> list[str]:
    """Resolve Google OAuth scopes for requested services.

    Sheets defaults to strictly read-only unless allow_sheets_writeback is True.
    Gmail is ALWAYS strictly gmail.readonly.
    """
    scopes: list[str] = []
    for raw in services:
        svc = raw.strip().lower()
        if svc == "sheets":
            scope = SHEETS_WRITE if allow_sheets_writeback else SHEETS_READONLY
            if scope not in scopes:
                scopes.append(scope)
        elif svc == "gmail":
            if GMAIL_READONLY not in scopes:
                scopes.append(GMAIL_READONLY)
        elif svc:
            raise ValueError(f"Unsupported Google service: '{svc}'. Expected 'sheets' or 'gmail'.")
    if not scopes:
        raise ValueError("At least one Google service ('sheets' or 'gmail') must be specified.")
    return scopes


def save_token_json(token_path: Path, token_data: dict[str, Any]) -> Path:
    """Persist an OAuth token JSON file with restrictive 0600 permissions where supported."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(token_data, indent=2) + "\n"
    token_path.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(token_path, 0o600)
    return token_path


def _import_google_auth() -> tuple[Any, Any, Any]:
    """Lazily import google-auth primitives, raising a clear error if not installed."""
    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2 import credentials as oauth2_credentials
        from google.oauth2 import service_account as sa_credentials
    except ImportError as exc:
        raise GoogleAuthError(
            "Google authentication libraries are not installed. "
            "Install 'google-auth' (for example: pip install google-auth) to use Google Sheets or Gmail."
        ) from exc
    return (oauth2_credentials, sa_credentials, GoogleAuthRequest)


def _granted_scopes_from_token_file(token_path: Path) -> list[str]:
    """Read the granted scopes recorded in the stored OAuth token JSON (never logs token values)."""
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("scopes") or data.get("scope") or []
    if isinstance(raw, str):
        raw = raw.split()
    return [str(x) for x in raw if str(x).strip()]


def _missing_scopes(required: Sequence[str], granted: Sequence[str]) -> list[str]:
    """Return required scopes not covered by granted scopes (Sheets write scope satisfies read-only)."""
    granted_set = set(granted)
    missing: list[str] = []
    for scope in required:
        if scope in granted_set:
            continue
        if scope == SHEETS_READONLY and SHEETS_WRITE in granted_set:
            continue
        missing.append(scope)
    return missing


def load_google_credentials(
    scopes: Sequence[str],
    settings: Settings | None = None,
) -> Any:
    """Load Google credentials from either a service account file or an installed-app OAuth token file."""
    s = settings or get_settings()
    scope_list = list(scopes)
    oauth2_credentials, sa_credentials, google_auth_request = _import_google_auth()

    # 1. Service account JSON (optional)
    if s.google_service_account_path and s.google_service_account_path.exists():
        creds = sa_credentials.Credentials.from_service_account_file(
            str(s.google_service_account_path),
            scopes=scope_list,
        )
        if not creds.valid or not creds.token:
            creds.refresh(google_auth_request())
        return creds

    # 2. Installed-app OAuth token JSON stored under data/
    token_path = s.google_oauth_token_path
    if token_path.exists():
        # Load the token with the scopes it was actually granted on disk. Passing scopes=scope_list
        # here would override the stored multi-service scopes, so a later refresh would send the
        # narrower list to Google (invalid_scope) and could clobber the saved scopes on disk.
        creds = oauth2_credentials.Credentials.from_authorized_user_file(str(token_path))
        granted = _granted_scopes_from_token_file(token_path) or list(getattr(creds, "scopes", None) or [])
        missing = _missing_scopes(scope_list, granted)
        if granted and missing:
            raise GoogleAuthError(
                f"Google OAuth token at {token_path} does not grant the required scope(s): "
                f"{', '.join(missing)}. Re-run: python -m app.cli google-auth --services sheets,gmail"
            )
        if creds.expired and creds.refresh_token:
            creds.refresh(google_auth_request())
            try:
                refreshed = json.loads(creds.to_json())
                if isinstance(refreshed, dict):
                    save_token_json(token_path, refreshed)
            except Exception:
                pass
        if not creds.valid:
            raise GoogleAuthError(
                f"Google OAuth token at {token_path} is expired or invalid. "
                "Re-run: python -m app.cli google-auth --services sheets,gmail"
            )
        return creds

    raise GoogleAuthError(
        "No Google credentials found. Download an OAuth Desktop client JSON to "
        f"{s.google_oauth_credentials_path} and run "
        "'python -m app.cli google-auth --services sheets,gmail' (or set GOOGLE_SERVICE_ACCOUNT_PATH)."
    )


def get_bearer_token(
    scopes: Sequence[str],
    settings: Settings | None = None,
) -> str:
    """Return a valid OAuth2 bearer access token for the given scopes."""
    creds = load_google_credentials(scopes, settings=settings)
    token = getattr(creds, "token", None)
    if not token:
        raise GoogleAuthError("Loaded Google credentials did not provide an access token.")
    return str(token)


def get_google_auth_status(settings: Settings | None = None) -> dict[str, Any]:
    """Return non-secret Google credential status information."""
    s = settings or get_settings()
    return s.google_credentials_status()


def _load_oauth_client_config(credentials_path: Path) -> dict[str, Any]:
    if not credentials_path.exists():
        raise GoogleAuthError(
            f"OAuth client credentials file not found at {credentials_path}. "
            "Create a Desktop app OAuth client in Google Cloud Console and save the JSON there."
        )
    raw = json.loads(credentials_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        if "installed" in raw and isinstance(raw["installed"], dict):
            return dict(raw["installed"])
        if "web" in raw and isinstance(raw["web"], dict):
            return dict(raw["web"])
    raise GoogleAuthError(
        f"Invalid OAuth credentials file at {credentials_path}: expected top-level 'installed' or 'web' object."
    )


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return (verifier, challenge)


def _extract_code_from_user_input(raw_input: str) -> str:
    text = raw_input.strip()
    if text.startswith(("http://", "https://")):
        qs = parse_qs(urlparse(text).query)
        codes = qs.get("code", [])
        if codes:
            return codes[0].strip()
    return text


def run_installed_app_oauth_flow(
    services: Sequence[str],
    settings: Settings | None = None,
    no_browser: bool = False,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run the one-time installed-app OAuth2 flow (local loopback server or headless console fallback).

    Uses google-auth-oauthlib when available, or a built-in OAuth2 PKCE flow over httpx.
    Never called automatically; only triggered by explicit CLI invocation.
    """
    s = settings or get_settings()
    scopes = scopes_for_services(services, allow_sheets_writeback=s.google_sheets_allow_writeback)
    client_cfg = _load_oauth_client_config(s.google_oauth_credentials_path)
    client_id = str(client_cfg.get("client_id") or "")
    client_secret = str(client_cfg.get("client_secret") or "")
    auth_uri = str(client_cfg.get("auth_uri") or GOOGLE_AUTH_URI)
    token_uri = str(client_cfg.get("token_uri") or GOOGLE_TOKEN_URI)
    if not client_id:
        raise GoogleAuthError("OAuth credentials file is missing 'client_id'.")

    # Try google-auth-oauthlib first when browser mode is requested and library is installed
    if not no_browser:
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow

            flow = InstalledAppFlow.from_client_secrets_file(
                str(s.google_oauth_credentials_path),
                scopes=scopes,
            )
            creds = flow.run_local_server(port=0, open_browser=True)
            token_data = json.loads(creds.to_json())
            saved_path = save_token_json(s.google_oauth_token_path, token_data)
            return {
                "ok": True,
                "token_path": str(saved_path),
                "scopes": scopes,
                "mode": "local_server",
            }
        except ImportError:
            pass

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)

    code = ""
    redirect_uri = "http://127.0.0.1"

    if not no_browser:
        received: dict[str, str] = {}

        class _CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if qs.get("state", [""])[0] != state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid OAuth state parameter.")
                    return
                received["code"] = qs.get("code", [""])[0]
                received["error"] = qs.get("error", [""])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Authorisation complete. You may close this browser tab.")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}"
        auth_url = f"{auth_uri}?{urlencode({'client_id': client_id, 'redirect_uri': redirect_uri, 'response_type': 'code', 'scope': ' '.join(scopes), 'access_type': 'offline', 'prompt': 'consent', 'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': state})}"
        print(f"Open this authorisation URL in your browser:\n{auth_url}\n")
        with contextlib.suppress(Exception):
            webbrowser.open(auth_url)
        try:
            server.handle_request()
        finally:
            server.server_close()
        if received.get("error"):
            raise GoogleAuthError(f"OAuth authorisation denied: {received['error']}")
        code = received.get("code", "")
    else:
        redirect_uri = "http://127.0.0.1:1"
        auth_url = f"{auth_uri}?{urlencode({'client_id': client_id, 'redirect_uri': redirect_uri, 'response_type': 'code', 'scope': ' '.join(scopes), 'access_type': 'offline', 'prompt': 'consent', 'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': state})}"
        print("Headless Google OAuth authorisation (--no-browser)")
        print("1. Open this authorisation URL in any browser:")
        print(auth_url)
        print(
            "2. After granting access, your browser will redirect to http://127.0.0.1:1/?code=... "
            "(the page will not load; copy the full URL or the 'code' value from the address bar)."
        )
        raw_reply = input("Paste the full redirect URL or authorisation code here: ")
        code = _extract_code_from_user_input(raw_reply)

    if not code:
        raise GoogleAuthError("No OAuth authorisation code received.")

    token_payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    try:
        resp = client.post(token_uri, data=token_payload)
        resp.raise_for_status()
        tok = resp.json()
    finally:
        if own_client:
            client.close()

    token_data = {
        "token": tok.get("access_token", ""),
        "refresh_token": tok.get("refresh_token", ""),
        "token_uri": token_uri,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": scopes,
    }
    saved_path = save_token_json(s.google_oauth_token_path, token_data)
    return {
        "ok": True,
        "token_path": str(saved_path),
        "scopes": scopes,
        "mode": "headless_console" if no_browser else "local_server",
    }
