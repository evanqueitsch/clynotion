"""Google Workspace Directory sync — identity/roster only (not session PHI)."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from app.crypto import decrypt_utf8, encrypt_utf8
from app.google_oauth import (
    ENV_PUBLIC_BASE_URL,
    GOOGLE_AUTH_URL,
    GOOGLE_TOKEN_URL,
    _clean_env,
    _client_id,
    _client_secret,
    allowed_domains,
    make_state,
    public_base_url,
    verify_state,
)

DIRECTORY_SCOPE = "https://www.googleapis.com/auth/admin.directory.user.readonly"
DIRECTORY_SCOPES = f"openid email profile {DIRECTORY_SCOPE}"
DIRECTORY_USERS_URL = "https://admin.googleapis.com/admin/directory/v1/users"

ENV_TOKEN_PATH = "ATTUNE_WORKSPACE_TOKEN_PATH"
DEFAULT_TOKEN_PATH = ".attune_data/workspace_tokens.enc"
ENV_DIRECTORY_MODE = "ATTUNE_WORKSPACE_DIRECTORY"


@dataclass(frozen=True)
class WorkspaceUser:
    google_id: str
    email: str
    display_name: str
    suspended: bool = False
    org_unit: str = ""


class WorkspaceDirectoryError(RuntimeError):
    def __init__(self, code: str, *, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def directory_mode() -> str:
    """live|mock|off — mock returns synthetic directory users for local/dev."""
    raw = _clean_env(os.environ.get(ENV_DIRECTORY_MODE, "")).lower()
    if raw in ("live", "mock", "off"):
        return raw
    # Default: mock in non-google auth, live when google auth is configured.
    from app.auth import auth_mode

    return "live" if auth_mode() == "google" else "mock"


def directory_redirect_uri() -> str:
    base = public_base_url()
    if not base:
        raise RuntimeError(
            f"{ENV_PUBLIC_BASE_URL} is required for Workspace directory OAuth"
        )
    return f"{base}/auth/google/directory/callback"


def directory_authorization_url(state: str) -> str:
    params = {
        "client_id": _client_id(),
        "redirect_uri": directory_redirect_uri(),
        "response_type": "code",
        "scope": DIRECTORY_SCOPES,
        "state": state,
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent select_account",
    }
    domains = allowed_domains()
    if len(domains) == 1:
        params["hd"] = domains[0]
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def _token_path() -> Path:
    raw = _clean_env(os.environ.get(ENV_TOKEN_PATH, "")) or DEFAULT_TOKEN_PATH
    return Path(raw)


def _load_token_store() -> dict[str, Any]:
    path = _token_path()
    if not path.is_file():
        return {"version": 1, "practices": {}}
    try:
        payload = json.loads(decrypt_utf8(path.read_bytes()))
    except (ValueError, json.JSONDecodeError, OSError):
        return {"version": 1, "practices": {}}
    if not isinstance(payload, dict):
        return {"version": 1, "practices": {}}
    practices = payload.get("practices")
    if not isinstance(practices, dict):
        payload["practices"] = {}
    return payload


def _save_token_store(payload: dict[str, Any]) -> None:
    path = _token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypt_utf8(json.dumps(payload)))


def save_directory_tokens(
    practice_id: str,
    *,
    refresh_token: str,
    access_token: str = "",
    email: str = "",
) -> None:
    store = _load_token_store()
    practices = store.setdefault("practices", {})
    prior = practices.get(practice_id) if isinstance(practices.get(practice_id), dict) else {}
    row = {
        "refresh_token": refresh_token,
        "access_token": access_token,
        "email": email,
    }
    # Reconnecting Directory must not drop the separate send-only mailbox grant.
    if isinstance(prior, dict) and isinstance(prior.get("gmail_send"), dict):
        row["gmail_send"] = prior["gmail_send"]
    practices[practice_id] = row
    _save_token_store(store)


def clear_directory_tokens(practice_id: str) -> None:
    store = _load_token_store()
    practices = store.get("practices") or {}
    prior = practices.get(practice_id) if isinstance(practices.get(practice_id), dict) else None
    if not isinstance(prior, dict):
        return
    gmail = prior.get("gmail_send") if isinstance(prior.get("gmail_send"), dict) else None
    if gmail:
        practices[practice_id] = {"gmail_send": gmail}
    else:
        del practices[practice_id]
    store["practices"] = practices
    _save_token_store(store)


# Safe stored codes only. Never put a Google error_description or a token here.
GMAIL_SEND_ERROR_CODES = frozenset(
    {
        "gmail_send_exchange_failed",
        "gmail_send_token_missing",
        "gmail_send_identity_failed",
        "gmail_send_domain",
        "gmail_send_refresh_missing",
        "gmail_send_scope",
        "gmail_send_save_failed",
        "gmail_send_state",
        "gmail_send_session",
        "gmail_send_denied",
        "gmail_send_policy",
        "gmail_send_redirect",
        "gmail_send_missing",
        "gmail_send_access_expired",
    }
)


def save_gmail_send_tokens(
    practice_id: str,
    *,
    refresh_token: str,
    access_token: str = "",
    email: str = "",
    expires_in: int = 0,
) -> None:
    """Store the send-only mailbox grant without touching Directory tokens."""
    store = _load_token_store()
    practices = store.setdefault("practices", {})
    prior = practices.get(practice_id) if isinstance(practices.get(practice_id), dict) else {}
    row = dict(prior)
    row["gmail_send"] = {
        "refresh_token": refresh_token,
        "access_token": access_token,
        "email": email.strip().lower(),
        "obtained_at": int(time.time()),
        "expires_in": int(expires_in or 0),
    }
    row.pop("gmail_send_error", None)
    practices[practice_id] = row
    _save_token_store(store)


def note_gmail_send_error(practice_id: str, code: str) -> None:
    """Remember a safe connect failure without dropping Directory or a saved grant.

    If the token file exists but cannot be decrypted, leave it untouched.
    """
    safe = code if code in GMAIL_SEND_ERROR_CODES else "gmail_send_exchange_failed"
    path = _token_path()
    if path.is_file():
        try:
            json.loads(decrypt_utf8(path.read_bytes()))
        except (ValueError, json.JSONDecodeError, OSError):
            print("gmail_send_error_not_stored store_unreadable", flush=True)
            return
    store = _load_token_store()
    practices = store.setdefault("practices", {})
    prior = practices.get(practice_id) if isinstance(practices.get(practice_id), dict) else {}
    row = dict(prior)
    row["gmail_send_error"] = {"code": safe}
    practices[practice_id] = row
    _save_token_store(store)


def clear_gmail_send_tokens(practice_id: str) -> None:
    store = _load_token_store()
    practices = store.get("practices") or {}
    prior = practices.get(practice_id) if isinstance(practices.get(practice_id), dict) else None
    if not isinstance(prior, dict) or "gmail_send" not in prior:
        return
    row = dict(prior)
    row.pop("gmail_send", None)
    if row:
        practices[practice_id] = row
    else:
        del practices[practice_id]
    store["practices"] = practices
    _save_token_store(store)


def gmail_send_record(practice_id: str) -> dict[str, str]:
    store = _load_token_store()
    row = (store.get("practices") or {}).get(practice_id) or {}
    mail = row.get("gmail_send") if isinstance(row, dict) else None
    if not isinstance(mail, dict):
        return {}
    return {
        "refresh_token": str(mail.get("refresh_token") or ""),
        "access_token": str(mail.get("access_token") or ""),
        "email": str(mail.get("email") or "").strip().lower(),
        "obtained_at": str(int(mail.get("obtained_at") or 0)),
        "expires_in": str(int(mail.get("expires_in") or 0)),
    }


def _access_token_usable(mail: dict[str, str], *, now: Optional[float] = None) -> bool:
    access = mail.get("access_token") or ""
    if not access:
        return False
    obtained = int(mail.get("obtained_at") or 0)
    expires_in = int(mail.get("expires_in") or 0)
    if obtained <= 0 or expires_in <= 0:
        return True
    moment = time.time() if now is None else now
    return moment < obtained + expires_in - 30


def gmail_send_status(practice_id: str) -> dict[str, Any]:
    mail = gmail_send_record(practice_id)
    email = mail.get("email") or ""
    refresh = bool(mail.get("refresh_token"))
    access_ok = _access_token_usable(mail)
    connected = bool(email) and (refresh or access_ok)
    stored_error = ""
    if not connected:
        row = (_load_token_store().get("practices") or {}).get(practice_id) or {}
        err = row.get("gmail_send_error") if isinstance(row, dict) else None
        if isinstance(err, dict) and str(err.get("code") or "") in GMAIL_SEND_ERROR_CODES:
            stored_error = str(err.get("code"))
        elif mail.get("access_token") and not access_ok:
            stored_error = "gmail_send_access_expired"
    return {
        "connected": connected,
        "sender_email": email if connected else "",
        "refresh_saved": refresh and connected,
        "last_error": "" if connected else stored_error,
        "connect_url": "/auth/google/gmail-send/start",
        "scheduled_mail": "off",
    }


def directory_connection_status(practice_id: str) -> dict[str, Any]:
    mode = directory_mode()
    store = _load_token_store()
    row = (store.get("practices") or {}).get(practice_id) or {}
    connected = mode == "mock" or bool(row.get("refresh_token") or row.get("access_token"))
    return {
        "mode": mode,
        "connected": connected,
        "admin_email": str(row.get("email") or ""),
        "domain": (allowed_domains()[0] if allowed_domains() else ""),
        "connect_url": "/auth/google/directory/start",
    }


def exchange_directory_code(code: str) -> dict[str, str]:
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": _client_id(),
                "client_secret": _client_secret(),
                "redirect_uri": directory_redirect_uri(),
                "grant_type": "authorization_code",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code >= 400:
            raise WorkspaceDirectoryError("directory_token_exchange_failed")
        tokens = resp.json()
    access = str(tokens.get("access_token") or "").strip()
    refresh = str(tokens.get("refresh_token") or "").strip()
    if not access and not refresh:
        raise WorkspaceDirectoryError("directory_token_missing")
    email = ""
    if access:
        try:
            with httpx.Client(timeout=15.0) as client:
                info = client.get(
                    "https://openidconnect.googleapis.com/userinfo",
                    headers={"Authorization": f"Bearer {access}"},
                )
                if info.status_code < 400:
                    email = str((info.json() or {}).get("email") or "")
        except Exception:
            email = ""
    return {"access_token": access, "refresh_token": refresh, "email": email}


def _refresh_access_token(refresh_token: str) -> str:
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": _client_id(),
                "client_secret": _client_secret(),
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code >= 400:
            raise WorkspaceDirectoryError("directory_refresh_failed")
        access = str((resp.json() or {}).get("access_token") or "").strip()
    if not access:
        raise WorkspaceDirectoryError("directory_refresh_failed")
    return access


def _access_token_for_practice(practice_id: str) -> str:
    store = _load_token_store()
    row = (store.get("practices") or {}).get(practice_id) or {}
    refresh = str(row.get("refresh_token") or "").strip()
    access = str(row.get("access_token") or "").strip()
    if refresh:
        access = _refresh_access_token(refresh)
        row["access_token"] = access
        store.setdefault("practices", {})[practice_id] = row
        _save_token_store(store)
        return access
    if access:
        return access
    raise WorkspaceDirectoryError("directory_not_connected")


_RESOURCE_OU_SEGMENTS = frozenset(
    {
        "resources",
        "resource",
        "rooms",
        "room",
        "calendars",
        "conference rooms",
        "shared",
        "shared mailboxes",
        "service accounts",
    }
)


@dataclass
class DirectoryFetch:
    """One directory read. `complete` is true only when every page was read."""

    users: list[WorkspaceUser]
    skipped: dict[str, int]
    pages: int
    complete: bool
    error_code: str
    domain: str


def _ou_segments(path: str) -> list[str]:
    return [part.strip().lower() for part in (path or "").split("/") if part.strip()]


def classify_directory_row(
    row: dict[str, Any],
    domains: list[str],
    seen_emails: set[str],
) -> tuple[Optional[WorkspaceUser], str]:
    """Keep an active person, or a skip reason. Directory admin flags are ignored."""
    if not isinstance(row, dict):
        return None, "incomplete"
    if row.get("suspended"):
        return None, "suspended"
    if row.get("archived"):
        return None, "archived"
    if row.get("deletionTime"):
        return None, "deleted"
    if any(part in _RESOURCE_OU_SEGMENTS for part in _ou_segments(str(row.get("orgUnitPath") or ""))):
        return None, "shared_or_resource"
    email = str(row.get("primaryEmail") or "").strip().lower()
    google_id = str(row.get("id") or "").strip()
    if not email or not google_id or "@" not in email:
        return None, "incomplete"
    domain = email.rsplit("@", 1)[-1]
    if domains and domain not in domains:
        return None, "out_of_domain"
    if email in seen_emails:
        return None, "duplicate"
    name_obj = row.get("name") or {}
    display = ""
    if isinstance(name_obj, dict):
        display = str(name_obj.get("fullName") or "").strip()
    if not display:
        display = email.split("@", 1)[0]
    seen_emails.add(email)
    return (
        WorkspaceUser(
            google_id=google_id,
            email=email,
            display_name=display,
            suspended=False,
            org_unit=str(row.get("orgUnitPath") or ""),
        ),
        "",
    )


def consume_directory_pages(
    pages: list[dict[str, Any]],
    domains: list[str],
    *,
    max_pages: int = 50,
) -> DirectoryFetch:
    """Fold API pages into one list. Stops incomplete if a page token remains."""
    users: list[WorkspaceUser] = []
    skipped: dict[str, int] = {}
    seen: set[str] = set()
    domain = domains[0] if domains else ""
    consumed = 0
    leftover = False
    for page in pages:
        if consumed >= max_pages:
            leftover = True
            break
        consumed += 1
        if not isinstance(page, dict):
            return DirectoryFetch(users, skipped, consumed, False, "directory_list_failed", domain)
        for row in page.get("users") or []:
            person, reason = classify_directory_row(row if isinstance(row, dict) else {}, domains, seen)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            if person is not None:
                users.append(person)
        if page.get("nextPageToken"):
            leftover = True
        else:
            leftover = False
            break
    complete = consumed > 0 and not leftover
    error = "" if complete else "directory_page_limit"
    users.sort(key=lambda item: (item.display_name.casefold(), item.email))
    return DirectoryFetch(users, skipped, consumed, complete, error, domain)


def _mock_directory_users() -> list[WorkspaceUser]:
    domain = allowed_domains()[0] if allowed_domains() else "example.com"
    return [
        WorkspaceUser(
            google_id="mock-1",
            email=f"alex.supervisor@{domain}",
            display_name="Alex Supervisor",
        ),
        WorkspaceUser(
            google_id="mock-2",
            email=f"jamie.clinician@{domain}",
            display_name="Jamie Clinician",
        ),
        WorkspaceUser(
            google_id="mock-3",
            email=f"riley.clinician@{domain}",
            display_name="Riley Clinician",
        ),
    ]


_STATUS_CACHE: dict[str, tuple[float, dict[str, str], bool]] = {}


def account_block_reason(practice_id: str, email: str) -> str:
    """'' when the account may sign in. suspended or deleted when Directory says so.

    Uses the existing user-read scope. A failed or incomplete read does not lock
    everyone out. Mock and off modes do not call Google.
    """
    cleaned = (email or "").strip().lower()
    if not cleaned or "@" not in cleaned or directory_mode() != "live":
        return ""
    try:
        statuses, complete = _directory_statuses(practice_id)
    except Exception:
        return ""
    if statuses is None:
        return ""
    reason = statuses.get(cleaned, "")
    if reason:
        return reason
    if complete and cleaned not in statuses:
        return "deleted"
    return ""


def two_step_report(practice_id: str) -> str:
    """Per-person 2-Step flags when Directory returns them. Not the org-wide switch."""
    if directory_mode() != "live":
        return (
            "Workspace 2-Step Verification is turned on in the Google Admin console. "
            "This app cannot confirm that organization-wide switch. "
            "A connected Directory read can count per-person enrollment only."
        )
    rows = _directory_rows(practice_id)
    if not rows:
        return (
            "Directory is not returning 2-Step Verification fields. "
            "The organization-wide enforcement switch stays in the Google Admin console."
        )
    enrolled = sum(1 for row in rows if row.get("isEnrolledIn2Sv") is True)
    enforced = sum(1 for row in rows if row.get("isEnforcedIn2Sv") is True)
    if not any("isEnrolledIn2Sv" in row or "isEnforcedIn2Sv" in row for row in rows):
        return (
            "The directory read does not include 2-Step Verification fields. "
            "The organization-wide enforcement switch stays in the Google Admin console."
        )
    return (
        f"{enrolled} of {len(rows)} Workspace accounts are enrolled in 2-Step Verification. "
        f"{enforced} are marked enforced on the account. "
        "The organization-wide enforcement switch is not in this directory read."
    )


def _directory_rows(practice_id: str) -> list[dict[str, Any]]:
    if directory_mode() != "live":
        return []
    try:
        access = _access_token_for_practice(practice_id)
    except Exception:
        return []
    if not access:
        return []
    domains = allowed_domains()
    params = {"maxResults": "200", "projection": "full"}
    if domains:
        params["domain"] = domains[0]
    else:
        params["customer"] = "my_customer"
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.get(DIRECTORY_USERS_URL, params=params, headers={"Authorization": f"Bearer {access}"})
        if response.status_code != 200:
            return []
        payload = response.json()
    except Exception:
        return []
    users = payload.get("users") if isinstance(payload, dict) else None
    return [row for row in users or [] if isinstance(row, dict)]


def _directory_statuses(practice_id: str) -> tuple[Optional[dict[str, str]], bool]:
    cached = _STATUS_CACHE.get(practice_id)
    now = time.time()
    if cached and now - cached[0] < 60:
        return cached[1], cached[2]
    rows = _directory_rows(practice_id)
    if not rows and directory_mode() == "live":
        return None, False
    statuses: dict[str, str] = {}
    for row in rows:
        email = str(row.get("primaryEmail") or "").strip().lower()
        if not email:
            continue
        if row.get("deletionTime"):
            statuses[email] = "deleted"
        elif row.get("suspended") or row.get("archived"):
            statuses[email] = "suspended"
        else:
            statuses[email] = ""
    complete = True
    _STATUS_CACHE[practice_id] = (now, statuses, complete)
    return statuses, complete


def directory_names_readonly(practice_id: str) -> dict[str, str]:
    """Email to directory name. Uses a stored access token and does not write it."""
    mode = directory_mode()
    if mode == "off":
        return {}
    if mode == "mock":
        return {user.email.strip().lower(): user.display_name for user in _mock_directory_users() if user.display_name}
    store = _load_token_store()
    access = str(((store.get("practices") or {}).get(practice_id) or {}).get("access_token") or "").strip()
    if not access:
        return {}
    domains = allowed_domains()
    params = {"maxResults": "200", "orderBy": "email", "projection": "full"}
    if domains:
        params["domain"] = domains[0]
    else:
        params["customer"] = "my_customer"
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.get(
                DIRECTORY_USERS_URL,
                params=params,
                headers={"Authorization": f"Bearer {access}"},
            )
        if response.status_code != 200:
            return {}
        payload = response.json()
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    found: dict[str, str] = {}
    for row in payload.get("users") or []:
        if not isinstance(row, dict) or row.get("suspended"):
            continue
        email = str(row.get("primaryEmail") or "").strip().lower()
        name_obj = row.get("name") if isinstance(row.get("name"), dict) else {}
        given = str(name_obj.get("givenName") or "").strip()
        full = str(name_obj.get("fullName") or "").strip()
        chosen = given or full
        local = email.split("@", 1)[0] if "@" in email else ""
        if not email or not chosen or "@" in chosen:
            continue
        if " " not in chosen and chosen.casefold() == local.casefold():
            continue
        found[email] = chosen
    return found


def list_directory_fetch(practice_id: str) -> DirectoryFetch:
    """Read every Directory page for this practice's allowed domain.

    Scope is admin.directory.user.readonly. A Workspace admin must connect
    once; this does not use domain-wide delegation or Gmail contacts.
    """
    mode = directory_mode()
    domains = allowed_domains()
    domain = domains[0] if domains else ""
    if mode == "off":
        raise WorkspaceDirectoryError("directory_off")
    if mode == "mock":
        users = [
            user
            for user in _mock_directory_users()
            if not user.suspended and (not domains or user.email.rsplit("@", 1)[-1] in domains)
        ]
        users.sort(key=lambda item: (item.display_name.casefold(), item.email))
        return DirectoryFetch(users, {}, 1, True, "", domain)

    access = _access_token_for_practice(practice_id)
    params: dict[str, str] = {
        "maxResults": "200",
        "orderBy": "email",
        "projection": "full",
    }
    if domains:
        params["domain"] = domains[0]
    else:
        params["customer"] = "my_customer"

    pages: list[dict[str, Any]] = []
    page_token: Optional[str] = None
    seen_tokens: set[str] = set()
    with httpx.Client(timeout=30.0) as client:
        while len(pages) < 50:
            query = dict(params)
            if page_token:
                query["pageToken"] = page_token
            resp = client.get(
                DIRECTORY_USERS_URL,
                params=query,
                headers={"Authorization": f"Bearer {access}"},
            )
            if resp.status_code == 403:
                raise WorkspaceDirectoryError(
                    "directory_forbidden",
                    detail="Workspace admin consent required for Directory API",
                )
            if resp.status_code >= 400:
                raise WorkspaceDirectoryError(
                    "directory_list_failed",
                    detail=f"status_{resp.status_code}",
                )
            payload = resp.json() or {}
            if not isinstance(payload, dict):
                raise WorkspaceDirectoryError("directory_list_failed")
            pages.append(payload)
            page_token = str(payload.get("nextPageToken") or "")
            if not page_token or page_token in seen_tokens:
                break
            seen_tokens.add(page_token)
    return consume_directory_pages(pages, domains)


def list_directory_users(practice_id: str) -> list[WorkspaceUser]:
    return list_directory_fetch(practice_id).users


# Re-export helpers used by main for directory OAuth state cookies.
__all__ = [
    "DIRECTORY_SCOPE",
    "WorkspaceDirectoryError",
    "WorkspaceUser",
    "clear_directory_tokens",
    "directory_authorization_url",
    "directory_connection_status",
    "directory_mode",
    "directory_redirect_uri",
    "exchange_directory_code",
    "list_directory_users",
    "make_state",
    "save_directory_tokens",
    "verify_state",
]
