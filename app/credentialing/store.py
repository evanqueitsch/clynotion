"""Encrypted credentialing file. Atomic replace, same pattern as access roles."""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from app.credentialing.csvio import (
    PAYER_HEADERS_EXTENDED,
    PRACTICE_NETWORKS,
    ImportPlan,
    append_howto,
    display_payer_name,
    normalize_payer_name,
    union_labels,
)
from app.credentialing.link import apply_payer_link, build_link_plan
from app.crypto import decrypt_utf8, encrypt_utf8
from app.file_cache import DecryptedFileCache
from app.dates import DATE_HINT, calendar_date, parse_calendar_date, shift_calendar_date
from app.history_text import format_history_line

ENV_PATH = "ATTUNE_CREDENTIALING_DATA_PATH"
ENV_MODE = "ATTUNE_CREDENTIALING_PERSISTENCE"
DEFAULT_PATH = ".attune_data/credentialing.enc"

PAYER_TYPES = ("commercial", "medicaid_mco", "chip", "medicare", "tricare", "eap")
STATUSES = ("unknown", "pending", "in_network", "not_eligible", "needs_review")
SECRET_FIELDS = (
    "npi",
    "tin",
    "license_number",
    "caqh_id",
    "taxonomy",
    "promise_id",
    "payer_provider_id",
)
MASTERS = {"lcsw", "lsw", "lpc", "lapc", "lmft"}
_CLOCKS_MIGRATED = 0


def clocks_migrated_total() -> int:
    return _CLOCKS_MIGRATED


def _name_tokens(value: str) -> list[str]:
    return [part for part in "".join(ch if ch.isalnum() else " " for ch in value.casefold()).split() if part]


def _match_roster_person(subject_name: str, matrix: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Match a credentialing clinician to one roster person. Ambiguous names do not match."""
    tokens = _name_tokens(subject_name)
    if not tokens:
        return None
    exact = " ".join(tokens)
    by_exact = []
    loose = []
    for person in matrix:
        person_tokens = _name_tokens(str(person.get("display_name") or ""))
        if not person_tokens:
            continue
        if " ".join(person_tokens) == exact:
            by_exact.append(person)
            continue
        shorter, longer = (tokens, person_tokens) if len(tokens) <= len(person_tokens) else (person_tokens, tokens)
        if set(shorter) <= set(longer) and all(len(part) >= 3 for part in shorter):
            loose.append(person)
    if len(by_exact) == 1:
        return by_exact[0]
    if len(loose) == 1:
        return loose[0]
    return None


def mask_secret(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    last = raw[-4:] if len(raw) > 4 else raw
    return "•••••• " + last


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "row"


def _path() -> Path:
    raw = (os.environ.get(ENV_PATH) or DEFAULT_PATH).strip()
    return Path(raw)


def _file_mode() -> bool:
    return os.environ.get(ENV_MODE, "file") != "memory"


def _empty() -> dict[str, Any]:
    return {"version": 1, "practices": {}}


def _practice_blob() -> dict[str, Any]:
    return {
        "subjects": {},
        "payers": {},
        "enrollments": {},
        "reveal_audit": [],
    }


def license_conflict(payer: dict[str, Any], subject: dict[str, Any]) -> str:
    """Reason a clinician should be marked not eligible, or empty when there is no suggestion."""
    if subject.get("kind") != "clinician":
        return ""
    license_type = str(subject.get("license_type") or "").strip()
    rules = [str(item).strip() for item in (payer.get("accepts_licenses") or []) if str(item).strip()]
    if not license_type or not rules:
        return ""
    folded = {item.casefold() for item in rules}
    if "all" in folded:
        return ""
    accepted = {item.casefold() for item in rules if item.casefold() not in {"all", "masters"}}
    if "masters" in folded:
        accepted.update(MASTERS)
    if license_type.casefold() in accepted:
        return ""
    return f"{payer.get('name') or 'This payer'} does not accept {license_type}."


def _secret_delta(old: str, new: str) -> Optional[dict[str, str]]:
    if (old or "") == (new or ""):
        return None
    if not (new or ""):
        return {"old": "set" if old else "", "new": ""}
    if not (old or ""):
        return {"old": "", "new": "set"}
    return {"old": "set", "new": "changed"}


class CredentialingStore:
    def __init__(self) -> None:
        self._memory: Optional[dict[str, Any]] = None
        self._file_cache = DecryptedFileCache()

    def reset(self) -> None:
        self._memory = None
        self._file_cache.clear()
        if not _file_mode():
            self._memory = _empty()

    def _read(self) -> dict[str, Any]:
        if not _file_mode():
            if self._memory is None:
                self._memory = _empty()
            return self._memory
        path = _path()
        payload = self._file_cache.read_json(path, decrypt_utf8)
        if not isinstance(payload, dict):
            return _empty()
        payload.setdefault("practices", {})
        return payload

    def _save(self, payload: dict[str, Any]) -> None:
        if not _file_mode():
            self._memory = payload
            return
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = encrypt_utf8(json.dumps(payload))
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        self._file_cache.remember(path, payload)

    def _backup(self) -> str:
        if not _file_mode():
            return ""
        path = _path()
        if not path.is_file():
            return ""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = path.with_name(path.name + f".bak-{stamp}")
        shutil.copy2(path, dest)
        return dest.name

    def _practice(self, practice_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        practices = payload.setdefault("practices", {})
        row = practices.get(practice_id)
        if not isinstance(row, dict):
            row = _practice_blob()
            practices[practice_id] = row
        row.setdefault("subjects", {})
        row.setdefault("payers", {})
        row.setdefault("enrollments", {})
        row.setdefault("reveal_audit", [])
        row.setdefault("reportable_changes", [])
        row.setdefault("supervised_arrangements", [])
        row.setdefault("supervisor_relationships", [])
        row.setdefault("payer_approvals", [])
        return row

    def _load_practice(self, practice_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = self._read()
        return payload, self._practice(practice_id, payload)

    def _unique_id(self, bucket: dict[str, Any], name: str) -> str:
        base = _slug(name)
        candidate = base
        suffix = 2
        while candidate in bucket:
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def _by_name(self, bucket: dict[str, Any], name: str) -> Optional[dict[str, Any]]:
        for row in bucket.values():
            if isinstance(row, dict) and row.get("name") == name and not row.get("archived"):
                return row
        for row in bucket.values():
            if isinstance(row, dict) and row.get("name") == name:
                return row
        return None

    def _by_payer_name(self, bucket: dict[str, Any], name: str) -> Optional[dict[str, Any]]:
        """Payer match: trimmed, collapsed whitespace, case-insensitive.

        The stored name and any link aliases count. An active payer wins over
        an archived one, and an exact name wins over an alias, so a linked
        alias updates the kept payer instead of reviving the archived source.
        """
        key = normalize_payer_name(name)
        if not key:
            return None
        name_active: Optional[dict[str, Any]] = None
        alias_active: Optional[dict[str, Any]] = None
        name_archived: Optional[dict[str, Any]] = None
        alias_archived: Optional[dict[str, Any]] = None
        for row in bucket.values():
            if not isinstance(row, dict):
                continue
            name_match = normalize_payer_name(str(row.get("name") or "")) == key
            alias_match = any(
                normalize_payer_name(str(alias or "")) == key for alias in (row.get("aliases") or [])
            )
            if not name_match and not alias_match:
                continue
            if not row.get("archived"):
                if name_match and name_active is None:
                    name_active = row
                elif alias_match and not name_match and alias_active is None:
                    alias_active = row
                continue
            if name_match and name_archived is None:
                name_archived = row
            elif alias_match and alias_archived is None:
                alias_archived = row
        return name_active or alias_active or name_archived or alias_archived

    def reminder_view(self, practice_id: str) -> dict[str, Any]:
        """Non-secret fields the reminder pass needs."""
        _, row = self._load_practice(practice_id)
        subjects = []
        for item in row["subjects"].values():
            if not isinstance(item, dict):
                continue
            clocks = item.get("clocks") if isinstance(item.get("clocks"), dict) else {}
            subjects.append(
                {
                    "id": item.get("id") or "",
                    "name": item.get("name") or "",
                    "kind": item.get("kind") or "",
                    "archived": bool(item.get("archived")),
                    "license_expires_on": item.get("license_expires_on") or "",
                    "caqh_attested_on": item.get("caqh_attested_on") or "",
                    "clocks": {str(key): str(value) for key, value in clocks.items()},
                }
            )
        payers = []
        for item in row["payers"].values():
            if not isinstance(item, dict) or item.get("archived"):
                continue
            flag = item.get("credentials_expire", None)
            payers.append(
                {
                    "id": item.get("id") or "",
                    "name": item.get("name") or "",
                    "follow_up_days": item.get("follow_up_days") or 0,
                    "recredential_days": item.get("recredential_days") or 0,
                    "credentials_expire": flag if isinstance(flag, bool) else None,
                }
            )
        enrollments = []
        for item in row["enrollments"].values():
            if not isinstance(item, dict):
                continue
            flag = item.get("has_expiration", None)
            enrollments.append(
                {
                    "subject_id": item.get("subject_id") or "",
                    "payer_id": item.get("payer_id") or "",
                    "status": item.get("status") or "",
                    "submitted_on": item.get("submitted_on") or "",
                    "effective_on": item.get("effective_on") or "",
                    "expires_on": item.get("expires_on") or "",
                    "next_follow_up": item.get("next_follow_up") or "",
                    "has_expiration": flag if isinstance(flag, bool) else None,
                }
            )
        self.overlay_clocks(practice_id, subjects)
        return {"subjects": subjects, "payers": payers, "enrollments": enrollments}

    def overlay_clocks(self, practice_id: str, subjects: list[dict[str, Any]]) -> None:
        """Fill missing clock dates from credentials.enc for display and reminders. Does not write."""
        from app.comply.credentials import credential_store

        try:
            matrix = credential_store.matrix(practice_id)
        except Exception:
            return
        for subject in subjects:
            if subject.get("kind") != "clinician":
                continue
            match = _match_roster_person(str(subject.get("name") or ""), matrix)
            if not match:
                continue
            clocks = dict(subject.get("clocks") or {})
            for clock in match.get("clocks") or []:
                clock_id = str(clock.get("clock_id") or "")
                last = str(clock.get("last_completed") or "")
                if clock_id and last and clock_id not in clocks:
                    clocks[clock_id] = last[:10]
            subject["clocks"] = clocks
            if not subject.get("clinician_id") and match.get("clinician_id"):
                subject["clinician_id"] = match["clinician_id"]

    def migrate_clock_fields(self, practice_id: str) -> list[str]:
        """Copy missing clock dates onto subjects. Does not remove credential-store rows."""
        from app.comply.credentials import credential_store

        payload, row = self._load_practice(practice_id)
        try:
            matrix = credential_store.matrix(practice_id)
        except Exception:
            matrix = []
        changed = False
        added = 0
        for subject in row["subjects"].values():
            if not isinstance(subject, dict) or subject.get("kind") != "clinician":
                continue
            match = _match_roster_person(str(subject.get("name") or ""), matrix)
            if not match:
                continue
            if not subject.get("clinician_id") and match.get("clinician_id"):
                subject["clinician_id"] = match["clinician_id"]
                changed = True
            clocks = subject.get("clocks")
            if not isinstance(clocks, dict):
                clocks = {}
                subject["clocks"] = clocks
            for clock in match.get("clocks") or []:
                clock_id = str(clock.get("clock_id") or "")
                last = str(clock.get("last_completed") or "")
                if clock_id and last and clock_id not in clocks:
                    clocks[clock_id] = last[:10]
                    changed = True
                    added += 1
        if not changed:
            return []
        backups: list[str] = []
        if _file_mode():
            from app.credentialing.backup import backup_once

            for path in (_path(), credential_store._path):
                name = backup_once(path)
                if name:
                    backups.append(name)
        self._save(payload)
        global _CLOCKS_MIGRATED
        _CLOCKS_MIGRATED += added
        return backups

    def digest_enabled(self, practice_id: str) -> bool:
        _, row = self._load_practice(practice_id)
        settings = row.get("settings") if isinstance(row.get("settings"), dict) else {}
        return bool(settings.get("digest_enabled"))

    def set_digest_enabled(self, practice_id: str, enabled: bool) -> None:
        if _file_mode():
            from app.credentialing.backup import backup_once

            backup_once(_path())
        payload, row = self._load_practice(practice_id)
        settings = row.get("settings")
        if not isinstance(settings, dict):
            settings = {}
            row["settings"] = settings
        settings["digest_enabled"] = bool(enabled)
        self._save(payload)

    def public_grid(self, practice_id: str) -> dict[str, Any]:
        _, row = self._load_practice(practice_id)
        subjects = [
            _public_subject(item)
            for item in row["subjects"].values()
            if isinstance(item, dict)
        ]
        subjects.sort(key=lambda item: (0 if item["kind"] == "practice" else 1, item["name"].casefold()))
        payers = [_public_payer(item) for item in row["payers"].values() if isinstance(item, dict)]
        payers.sort(key=lambda item: item["name"].casefold())
        cells = []
        for payer in row["payers"].values():
            if not isinstance(payer, dict) or payer.get("archived"):
                continue
            for subject in row["subjects"].values():
                if not isinstance(subject, dict) or subject.get("archived"):
                    continue
                cells.append(_public_cell(row, subject, payer))
        return {"subjects": subjects, "payers": payers, "cells": cells}

    def reveal(
        self,
        practice_id: str,
        *,
        actor: str,
        subject_id: str,
        field: str,
        payer_id: str = "",
        action: str,
    ) -> str:
        if field not in SECRET_FIELDS:
            raise KeyError(field)
        payload, row = self._load_practice(practice_id)
        if field == "payer_provider_id":
            key = f"{subject_id}|{payer_id}"
            enrollment = row["enrollments"].get(key) or {}
            value = str(enrollment.get("payer_provider_id") or "")
        else:
            subject = row["subjects"].get(subject_id)
            if not isinstance(subject, dict):
                raise KeyError(subject_id)
            value = str(subject.get(field) or "")
        audit = row.setdefault("reveal_audit", [])
        audit.append(
            {
                "at": _now(),
                "actor": (actor or "").strip().lower(),
                "subject_id": subject_id,
                "payer_id": payer_id,
                "field": field,
                "action": action,
            }
        )
        self._save(payload)
        from app.compliance.audit_chain import note_from_request

        note_from_request(
            practice_id,
            action="view",
            object_type="credentialing",
            object_id=subject_id,
            actor=actor,
            diff={"field": field, "action": action},
        )
        return value

    def audit_for(self, practice_id: str, subject_id: str) -> list[dict[str, str]]:
        _, row = self._load_practice(practice_id)
        return [
            {
                "at": str(item.get("at") or ""),
                "actor": str(item.get("actor") or ""),
                "subject_id": str(item.get("subject_id") or ""),
                "payer_id": str(item.get("payer_id") or ""),
                "field": str(item.get("field") or ""),
                "action": str(item.get("action") or ""),
            }
            for item in row.get("reveal_audit") or []
            if isinstance(item, dict) and (not subject_id or item.get("subject_id") == subject_id)
        ]

    def save_subject(self, practice_id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("Name is required.")
        kind = str(body.get("kind") or "clinician").strip().lower()
        if kind not in {"practice", "clinician"}:
            raise ValueError("Kind must be practice or clinician.")
        subject_id = str(body.get("id") or "").strip()
        current = row["subjects"].get(subject_id) if subject_id else None
        if subject_id and not isinstance(current, dict):
            raise KeyError(subject_id)
        if current is None:
            subject_id = self._unique_id(row["subjects"], name)
            current = {"id": subject_id, "history": []}
            row["subjects"][subject_id] = current
        changes: dict[str, Any] = {}
        plain = {
            "name": name,
            "kind": kind,
            "license_type": str(body.get("license_type") or "").strip(),
            "hire_date": _date_or_blank(str(body.get("hire_date") or "")),
            "device": str(body.get("device") or "").strip(),
            "license_expires_on": _date_or_blank(str(body.get("license_expires_on") or "")),
            "caqh_attested_on": _date_or_blank(str(body.get("caqh_attested_on") or "")),
            "supervisor_id": str(body.get("supervisor_id") or "").strip(),
            "legal_name": str(body.get("legal_name") or "").strip(),
            "service_address": str(body.get("service_address") or "").strip(),
            "active": bool(body.get("active", True)),
        }
        if "license_state" in body:
            plain["license_state"] = str(body.get("license_state") or "").strip()
        if body.get("promise_specialty") is not None:
            plain["promise_specialty"] = str(body.get("promise_specialty") or "").strip()
        if body.get("group_assignment") is not None:
            plain["group_assignment"] = str(body.get("group_assignment") or "").strip()
        for key, value in plain.items():
            if current.get(key) != value:
                changes[key] = {"old": current.get(key) or "", "new": value}
            current[key] = value
        for key in ("npi", "tin", "license_number", "caqh_id", "taxonomy", "promise_id"):
            if key not in body or body.get(key) is None:
                continue
            new_value = str(body.get(key) or "").strip()
            delta = _secret_delta(str(current.get(key) or ""), new_value)
            if delta:
                changes[key] = delta
            current[key] = new_value
        incoming_clocks = body.get("clocks")
        if isinstance(incoming_clocks, dict):
            from app.platform.catalog import CREDENTIAL_CLOCKS

            allowed = {str(item["id"]) for item in CREDENTIAL_CLOCKS}
            clocks = current.setdefault("clocks", {})
            if not isinstance(clocks, dict):
                clocks = {}
                current["clocks"] = clocks
            for key, value in incoming_clocks.items():
                if key not in allowed:
                    continue
                text = "" if value is None else str(value).strip()
                if not text:
                    if clocks.get(key):
                        changes[key] = {"old": clocks.get(key) or "", "new": ""}
                    clocks[key] = ""
                    continue
                saved = _date_or_blank(text)
                if clocks.get(key) != saved:
                    changes[key] = {"old": clocks.get(key) or "", "new": saved}
                clocks[key] = saved
        current["id"] = subject_id
        current["updated_by"] = actor
        current["updated_at"] = _now()
        if changes:
            current.setdefault("history", []).append(
                {"at": current["updated_at"], "by": actor, "source": "manual", "changes": changes}
            )
        self._save(payload)
        if changes:
            from app.compliance.audit_chain import note_from_request

            note_from_request(
                practice_id,
                action="update" if body.get("id") else "create",
                object_type="credentialing_subject",
                object_id=subject_id,
                actor=actor,
                diff=changes,
            )
        return _public_subject(current)

    def backup_store(self) -> None:
        if not _file_mode():
            return
        from app.credentialing.backup import backup_once

        backup_once(_path())

    def list_subject_names(self, practice_id: str) -> list[dict[str, str]]:
        _, row = self._load_practice(practice_id)
        found: list[dict[str, str]] = []
        for subject in row["subjects"].values():
            if not isinstance(subject, dict) or subject.get("archived"):
                continue
            found.append(
                {
                    "id": str(subject.get("id") or ""),
                    "name": str(subject.get("name") or ""),
                    "kind": str(subject.get("kind") or ""),
                }
            )
        return found

    def public_subject(self, practice_id: str, subject_id: str) -> Optional[dict[str, Any]]:
        _, row = self._load_practice(practice_id)
        subject = row["subjects"].get(subject_id)
        if not isinstance(subject, dict):
            return None
        return _public_subject(subject)

    def set_specialties(
        self, practice_id: str, subject_id: str, names: list[str], *, actor: str
    ) -> None:
        """Narrow write: specialties only. Other credentialing fields stay as they are."""
        self.backup_store()
        payload, row = self._load_practice(practice_id)
        subject = row["subjects"].get(subject_id)
        if not isinstance(subject, dict):
            raise KeyError(subject_id)
        cleaned: list[str] = []
        for name in names:
            text = str(name or "").strip()
            if text and text not in cleaned:
                cleaned.append(text)
        old = [str(item) for item in (subject.get("specialties") or []) if str(item).strip()]
        if old != cleaned:
            subject.setdefault("history", []).append(
                {
                    "at": _now(),
                    "by": (actor or "").strip().lower(),
                    "source": "employee_view",
                    "changes": {"specialties": {"old": ", ".join(old), "new": ", ".join(cleaned)}},
                }
            )
        subject["specialties"] = cleaned
        subject["updated_by"] = (actor or "").strip().lower()
        subject["updated_at"] = _now()
        self._save(payload)

    def apply_approved_field(
        self, practice_id: str, subject_id: str, field: str, value: str, *, actor: str
    ) -> None:
        """Apply one approved field through the normal subject save. Backs up first."""
        self.backup_store()
        _, row = self._load_practice(practice_id)
        subject = row["subjects"].get(subject_id)
        if not isinstance(subject, dict):
            raise KeyError(subject_id)
        from app.platform.catalog import CREDENTIAL_CLOCKS

        clocks_allowed = {str(item["id"]) for item in CREDENTIAL_CLOCKS}
        raw_clocks = subject.get("clocks") if isinstance(subject.get("clocks"), dict) else {}
        body: dict[str, Any] = {
            "id": subject_id,
            "name": subject.get("name") or "",
            "kind": subject.get("kind") or "clinician",
            "license_type": subject.get("license_type") or "",
            "hire_date": subject.get("hire_date") or "",
            "device": subject.get("device") or "",
            "license_state": subject.get("license_state") or "",
            "license_expires_on": subject.get("license_expires_on") or "",
            "caqh_attested_on": subject.get("caqh_attested_on") or "",
            "supervisor_id": subject.get("supervisor_id") or "",
            "legal_name": subject.get("legal_name") or "",
            "service_address": subject.get("service_address") or "",
            "active": bool(subject.get("active", True)),
            "npi": subject.get("npi") or "",
            "tin": subject.get("tin") or "",
            "license_number": subject.get("license_number") or "",
            "caqh_id": subject.get("caqh_id") or "",
            "taxonomy": subject.get("taxonomy") or "",
            "promise_id": subject.get("promise_id") or "",
            "clocks": {str(key): "" if item is None else str(item) for key, item in raw_clocks.items()},
        }
        text = "" if value is None else str(value).strip()
        if field in clocks_allowed:
            body["clocks"][field] = text
        elif field in body and field not in {"id", "name", "kind", "clocks"}:
            body[field] = text
        else:
            raise ValueError("That field cannot be approved here.")
        self.save_subject(practice_id, body, actor=actor)

    def save_payer(self, practice_id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("Payer name is required.")
        kind = str(body.get("type") or "").strip().lower()
        if kind not in PAYER_TYPES:
            raise ValueError("Payer type is not one of the allowed values.")
        payer_id = str(body.get("id") or "").strip()
        current = row["payers"].get(payer_id) if payer_id else None
        if payer_id and not isinstance(current, dict):
            raise KeyError(payer_id)
        if current is None:
            payer_id = self._unique_id(row["payers"], name)
            current = {"id": payer_id}
            row["payers"][payer_id] = current
        family = body.get("family_members") or []
        licenses = body.get("accepts_licenses") or []
        counties = body.get("counties") or []
        current.update(
            {
                "id": payer_id,
                "name": name,
                "type": kind,
                "family_members": [str(item).strip() for item in family if str(item).strip()],
                "accepts_licenses": [str(item).strip() for item in licenses if str(item).strip()],
                "notes": str(body.get("notes") or "").strip(),
                "parent_payer": str(body.get("parent_payer") or "").strip(),
                "counties": [str(item).strip() for item in counties if str(item).strip()],
                "archived": bool(current.get("archived")),
                "updated_by": actor,
                "updated_at": _now(),
            }
        )
        if "billing_program" in body and body.get("billing_program") is not None:
            program = str(body.get("billing_program") or "").strip().lower()
            if program not in {"", "medicare", "ma", "performcare", "other"}:
                raise ValueError("Unknown billing program.")
            old_program = current.get("billing_program")
            old_norm = "" if old_program is None else str(old_program)
            if program != old_norm and not (program == "" and old_program is None):
                current["billing_program"] = program
                from app.compliance.audit_chain import note_from_request

                note_from_request(
                    practice_id,
                    action="update",
                    object_type="payer_billing_program",
                    object_id=payer_id,
                    actor=actor,
                    diff={"billing_program": {"old": old_norm, "new": program}},
                )
        if "credentials_expire" in body:
            flag = body.get("credentials_expire")
            if isinstance(flag, bool):
                current["credentials_expire"] = flag
            else:
                current.pop("credentials_expire", None)
        if "electronic_payer_id" in body:
            current["electronic_payer_id"] = str(body.get("electronic_payer_id") or "").strip()
        else:
            current.setdefault("electronic_payer_id", "")
        if "practice_network" in body:
            current["practice_network"] = _practice_network(body.get("practice_network"))
        else:
            current["practice_network"] = _practice_network(current.get("practice_network"))
        if "practice_network_note" in body:
            current["practice_network_note"] = str(body.get("practice_network_note") or "").strip()
        else:
            current.setdefault("practice_network_note", "")
        self._save(payload)
        return _public_payer(current)

    def mark_created_by_hire(
        self, practice_id: str, subject_id: str, hire_id: str, enrollment_keys: list[str]
    ) -> None:
        """Tag only the subject and cells this hire just created."""
        payload, row = self._load_practice(practice_id)
        subject = row["subjects"].get(subject_id)
        if isinstance(subject, dict) and not subject.get("created_by_hire"):
            subject["created_by_hire"] = hire_id
        for key in enrollment_keys:
            enrollment = row["enrollments"].get(key)
            if isinstance(enrollment, dict) and not enrollment.get("created_by_hire"):
                enrollment["created_by_hire"] = hire_id
        self._save(payload)

    def remove_created_by_hire(self, practice_id: str, hire_id: str) -> None:
        """Drop credentialing rows this hire created. Every other row stays."""
        payload, row = self._load_practice(practice_id)
        changed = False
        for subject_id, subject in list(row["subjects"].items()):
            if isinstance(subject, dict) and subject.get("created_by_hire") == hire_id:
                row["subjects"].pop(subject_id, None)
                changed = True
        for key, enrollment in list(row["enrollments"].items()):
            if isinstance(enrollment, dict) and enrollment.get("created_by_hire") == hire_id:
                row["enrollments"].pop(key, None)
                changed = True
        if changed:
            self._save(payload)

    def archive_subject(self, practice_id: str, subject_id: str, *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        current = row["subjects"].get(subject_id)
        if not isinstance(current, dict):
            raise KeyError(subject_id)
        current["archived"] = True
        current["updated_by"] = actor
        current["updated_at"] = _now()
        self._save(payload)
        return _public_subject(current)

    def restore_subject(self, practice_id: str, subject_id: str, *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        current = row["subjects"].get(subject_id)
        if not isinstance(current, dict):
            raise KeyError(subject_id)
        current["archived"] = False
        current["updated_by"] = actor
        current["updated_at"] = _now()
        self._save(payload)
        return _public_subject(current)

    def archive_payer(self, practice_id: str, payer_id: str, *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        current = row["payers"].get(payer_id)
        if not isinstance(current, dict):
            raise KeyError(payer_id)
        current["archived"] = True
        current["updated_by"] = actor
        current["updated_at"] = _now()
        self._save(payload)
        return _public_payer(current)

    def restore_payer(self, practice_id: str, payer_id: str, *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        current = row["payers"].get(payer_id)
        if not isinstance(current, dict):
            raise KeyError(payer_id)
        if current.get("merged_into"):
            raise ValueError("This payer was linked into another payer. It stays archived.")
        current["archived"] = False
        current["updated_by"] = actor
        current["updated_at"] = _now()
        self._save(payload)
        return _public_payer(current)

    def preview_payer_link(self, practice_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Compute a link preview. Does not write."""
        _, row = self._load_practice(practice_id)
        preview, _resolved = build_link_plan(row, body)
        return preview

    def commit_payer_link(self, practice_id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """Link payers after a ready preview. Archives the other payer records."""
        payload, row = self._load_practice(practice_id)
        preview, resolved = build_link_plan(row, body)
        if not preview.get("ready"):
            if preview.get("errors"):
                raise ValueError(str(preview["errors"][0]))
            pending = "; ".join(str(item) for item in (preview.get("unresolved") or []))
            raise ValueError("Resolve every conflict before linking. " + pending)
        self._backup()
        apply_payer_link(row, resolved, actor=(actor or "").strip().lower(), when=_now())
        self._save(payload)
        kept = row["payers"][str(resolved.get("keep_id") or "")]
        return {
            "ok": True,
            "payer": _public_payer(kept),
            "archived_ids": list(resolved.get("archived_ids") or []),
            "aliases": list(kept.get("aliases") or []),
        }

    def link_events(self, practice_id: str) -> list[dict[str, Any]]:
        _, row = self._load_practice(practice_id)
        return [dict(item) for item in (row.get("link_audit") or []) if isinstance(item, dict)]

    def record_people_export(self, practice_id: str, *, actor: str) -> None:
        """Log a sensitive people.csv export. The values themselves are not stored."""
        payload, row = self._load_practice(practice_id)
        audit = row.setdefault("reveal_audit", [])
        now = _now()
        actor_email = (actor or "").strip().lower()
        for subject in row["subjects"].values():
            if not isinstance(subject, dict) or subject.get("archived"):
                continue
            audit.append(
                {
                    "at": now,
                    "actor": actor_email,
                    "subject_id": subject.get("id") or "",
                    "payer_id": "",
                    "field": "people.csv",
                    "action": "export",
                }
            )
        self._save(payload)

    def save_enrollment(self, practice_id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        subject = row["subjects"].get(str(body.get("subject_id") or ""))
        payer = row["payers"].get(str(body.get("payer_id") or ""))
        if not isinstance(subject, dict) or not isinstance(payer, dict):
            raise KeyError("subject or payer")
        status = str(body.get("status") or "unknown").strip()
        if status not in STATUSES:
            raise ValueError("Unknown enrollment status.")
        note = str(body.get("note") or "")
        conflict = license_conflict(payer, subject)
        if conflict and status not in {"not_eligible", "unknown"} and not note.strip():
            raise ValueError("Overriding not eligible requires a note.")
        key = f"{subject['id']}|{payer['id']}"
        updated = _enrollment_dates(body, status=status, note=note)
        current = row["enrollments"].get(key)
        if not isinstance(current, dict):
            current = {
                "subject_id": subject["id"],
                "payer_id": payer["id"],
                "status": "unknown",
                "submitted_on": "",
                "effective_on": "",
                "expires_on": "",
                "payer_provider_id": "",
                "next_follow_up": "",
                "note": "",
                "history": [],
            }
            row["enrollments"][key] = current
        changes: dict[str, Any] = {}
        for field, value in updated.items():
            old = current.get(field, None)
            if _same_enrollment_value(old, value):
                current[field] = value
                continue
            changes[field] = {"old": "" if old is None else old, "new": value}
            current[field] = value
        if "payer_provider_id" in body and body.get("payer_provider_id") is not None:
            new_secret = str(body.get("payer_provider_id") or "").strip()
            delta = _secret_delta(str(current.get("payer_provider_id") or ""), new_secret)
            if delta:
                changes["payer_provider_id"] = delta
            current["payer_provider_id"] = new_secret
        current["updated_by"] = actor
        current["updated_at"] = _now()
        if changes:
            current.setdefault("history", []).append(
                {"at": current["updated_at"], "by": actor, "source": "manual", "changes": changes}
            )
        self._save(payload)
        return _public_cell(row, subject, payer)

    def add_reportable_change(
        self, practice_id: str, body: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        """Record one address, ownership, or adverse-action change. Does not edit enrollments."""
        kind = str(body.get("kind") or "").strip().lower()
        if kind not in {"address", "ownership", "adverse_action"}:
            raise ValueError("Choose address, ownership, or adverse action.")
        noted_on = parse_calendar_date(str(body.get("noted_on") or ""))
        if not noted_on:
            raise ValueError("Enter the date the change was logged. " + DATE_HINT)
        payload, row = self._load_practice(practice_id)
        subject_id = str(body.get("subject_id") or "").strip()
        subject = row["subjects"].get(subject_id)
        if not isinstance(subject, dict) or subject.get("archived"):
            raise KeyError(subject_id)
        from app.credentialing.matrix import WINDOWS

        days = WINDOWS[kind]
        change = {
            "id": "chg-" + uuid.uuid4().hex[:12],
            "subject_id": subject_id,
            "kind": kind,
            "noted_on": noted_on,
            "due_on": shift_calendar_date(noted_on, days),
            "days": days,
            "proof_filename": "",
            "proof_sha256": "",
            "proof_size": 0,
            "actor": actor,
            "created_at": _now(),
        }
        row.setdefault("reportable_changes", []).append(change)
        self._save(payload)
        return dict(change)

    def reportable_changes(self, practice_id: str) -> list[dict[str, Any]]:
        _, row = self._load_practice(practice_id)
        return [dict(item) for item in (row.get("reportable_changes") or []) if isinstance(item, dict)]

    def attach_reportable_proof(
        self, practice_id: str, change_id: str, *, filename: str, digest: str, size: int
    ) -> dict[str, Any]:
        payload, row = self._load_practice(practice_id)
        found = next(
            (item for item in (row.get("reportable_changes") or []) if isinstance(item, dict) and item.get("id") == change_id),
            None,
        )
        if found is None:
            raise KeyError(change_id)
        found["proof_filename"] = filename
        found["proof_sha256"] = digest
        found["proof_size"] = size
        self._save(payload)
        return dict(found)

    def remove_reportable_change(self, practice_id: str, change_id: str) -> dict[str, Any]:
        """Drop one change this feature stored. Other credentialing rows stay."""
        payload, row = self._load_practice(practice_id)
        changes = [item for item in (row.get("reportable_changes") or []) if isinstance(item, dict)]
        kept = [item for item in changes if item.get("id") != change_id]
        if len(kept) == len(changes):
            raise KeyError(change_id)
        removed = next(item for item in changes if item.get("id") == change_id)
        row["reportable_changes"] = kept
        self._save(payload)
        return dict(removed)

    def save_supervisor_relationship(
        self, practice_id: str, body: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        from app.credentialing.supervision import prepare_relationship, public_relationship

        payload, row = self._load_practice(practice_id)
        prepared, diff = prepare_relationship(row, body)
        items = [item for item in (row.get("supervisor_relationships") or []) if isinstance(item, dict)]
        current = next((item for item in items if item.get("id") == prepared["id"]), None)
        creating = current is None
        if creating:
            current = {}
            items.append(current)
        current.clear()
        current.update(prepared)
        row["supervisor_relationships"] = items
        self._save(payload)
        self._audit_supervision(
            practice_id,
            action="create" if creating else "update",
            object_type="supervisor_relationship",
            object_id=str(prepared["id"]),
            actor=actor,
            diff=diff,
        )
        return public_relationship(row, current)

    def save_payer_approval(
        self, practice_id: str, body: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        from app.credentialing.supervision import prepare_approval, public_approval

        payload, row = self._load_practice(practice_id)
        prepared, diff = prepare_approval(row, body)
        items = [item for item in (row.get("payer_approvals") or []) if isinstance(item, dict)]
        current = next((item for item in items if item.get("id") == prepared["id"]), None)
        creating = current is None
        if creating:
            current = {}
            items.append(current)
        proof = {
            "proof_filename": (current or {}).get("proof_filename") or "",
            "proof_sha256": (current or {}).get("proof_sha256") or "",
            "proof_size": (current or {}).get("proof_size") or 0,
        }
        current.clear()
        current.update(prepared)
        current.update(proof)
        row["payer_approvals"] = items
        self._save(payload)
        self._audit_supervision(
            practice_id,
            action="create" if creating else "update",
            object_type="payer_approval",
            object_id=str(prepared["id"]),
            actor=actor,
            diff=diff,
        )
        return public_approval(current)

    def attach_approval_proof(
        self, practice_id: str, approval_id: str, *, filename: str, digest: str, size: int
    ) -> dict[str, Any]:
        from app.credentialing.supervision import public_approval

        payload, row = self._load_practice(practice_id)
        found = next(
            (
                item
                for item in (row.get("payer_approvals") or [])
                if isinstance(item, dict) and item.get("id") == approval_id
            ),
            None,
        )
        if found is None:
            raise KeyError(approval_id)
        found["proof_filename"] = filename
        found["proof_sha256"] = digest
        found["proof_size"] = size
        self._save(payload)
        self._audit_supervision(
            practice_id,
            action="update",
            object_type="payer_approval",
            object_id=approval_id,
            actor="",
            diff={"proof_attached": True},
        )
        return public_approval(found)

    def _audit_supervision(
        self,
        practice_id: str,
        *,
        action: str,
        object_type: str,
        object_id: str,
        actor: str,
        diff: dict[str, Any],
    ) -> None:
        from app.compliance.audit_chain import note_from_request

        note_from_request(
            practice_id,
            action=action,
            object_type=object_type,
            object_id=object_id,
            actor=actor,
            diff=diff,
        )

    def commit_import(self, practice_id: str, plan: ImportPlan, *, actor: str) -> str:
        if plan.errors:
            raise ValueError("Fix the import errors before confirming.")
        backup = self._backup()
        payload, row = self._load_practice(practice_id)
        when = _now()
        for item in plan.payers:
            self._upsert_payer(row, item, actor=actor, when=when)
        for item in plan.subjects:
            self._upsert_subject(row, item, actor=actor, when=when)
        for item in plan.cells:
            self._upsert_cell(row, item, actor=actor, when=when)
        self._save(payload)
        return backup

    def _upsert_payer(self, row: dict[str, Any], item: dict[str, Any], *, actor: str, when: str) -> None:
        """Additive payer playbook write. Blank incoming fields keep the stored value.

        Does not touch subjects, enrollments, counties, parent payer, credential
        expiration, or secret fields. A matched payer keeps its stored name.
        """
        current = self._by_payer_name(row["payers"], item["name"])
        creating = current is None
        if creating:
            shown = display_payer_name(str(item.get("name") or ""))
            payer_id = self._unique_id(row["payers"], shown)
            current = {
                "id": payer_id,
                "name": shown,
                "type": str(item.get("type") or "").strip() or "commercial",
                "family_members": [],
                "accepts_licenses": [],
                "notes": "",
                "parent_payer": "",
                "counties": [],
                "electronic_payer_id": "",
                "practice_network": "unknown",
                "practice_network_note": "",
                "archived": False,
            }
            row["payers"][payer_id] = current
        incoming_type = str(item.get("type") or "").strip()
        if not creating and incoming_type and not str(current.get("type") or "").strip():
            current["type"] = incoming_type
        family = [str(part).strip() for part in (item.get("family_members") or []) if str(part).strip()]
        if family:
            current["family_members"] = union_labels(list(current.get("family_members") or []), family)
        licenses = [str(part).strip() for part in (item.get("accepts_licenses") or []) if str(part).strip()]
        if licenses:
            current["accepts_licenses"] = union_labels(list(current.get("accepts_licenses") or []), licenses)
        incoming_notes = str(item.get("notes") or "")
        if incoming_notes.strip():
            current["notes"] = append_howto(str(current.get("notes") or ""), incoming_notes)
        electronic = str(item.get("electronic_payer_id") or "").strip()
        if electronic:
            current["electronic_payer_id"] = electronic
        network = str(item.get("practice_network") or "").strip()
        if network in PRACTICE_NETWORKS:
            current["practice_network"] = network
        elif creating:
            current["practice_network"] = "unknown"
        network_note = str(item.get("practice_network_note") or "").strip()
        if network_note:
            current["practice_network_note"] = network_note
        current["archived"] = False
        current["updated_by"] = actor
        current["updated_at"] = when
        current.setdefault("id", self._unique_id(row["payers"], str(current.get("name") or item["name"])))

    def _upsert_subject(self, row: dict[str, Any], item: dict[str, Any], *, actor: str, when: str) -> None:
        current = self._by_name(row["subjects"], item["name"])
        changes: dict[str, Any] = {}
        if current is None:
            subject_id = self._unique_id(row["subjects"], item["name"])
            current = {"id": subject_id, "history": [], "active": True, "archived": False}
            row["subjects"][subject_id] = current
        fields = {
            "name": item["name"],
            "kind": item["kind"],
            "license_type": item["license_type"],
            "hire_date": item["hire_date"],
            "device": item["device"],
            "npi": item["npi"],
            "tin": item["tin"],
            "license_number": item["license_number"],
            "caqh_id": item["caqh_id"],
        }
        for key, value in fields.items():
            old = str(current.get(key) or "")
            new = str(value or "")
            if old == new:
                continue
            if key in SECRET_FIELDS:
                delta = _secret_delta(old, new)
                if delta:
                    changes[key] = delta
            else:
                changes[key] = {"old": old, "new": new}
            current[key] = new
        current["updated_by"] = actor
        current["updated_at"] = when
        current.setdefault("active", True)
        if changes:
            current.setdefault("history", []).append(
                {"at": when, "by": actor, "source": "import", "changes": changes}
            )

    def _upsert_cell(self, row: dict[str, Any], item: dict[str, Any], *, actor: str, when: str) -> None:
        payer = self._by_name(row["payers"], item["payer"])
        subject = self._by_name(row["subjects"], item["subject"])
        if payer is None or subject is None:
            raise ValueError("Import row does not match a payer and subject.")
        key = f"{subject['id']}|{payer['id']}"
        current = row["enrollments"].get(key)
        if not isinstance(current, dict):
            current = {
                "subject_id": subject["id"],
                "payer_id": payer["id"],
                "status": "unknown",
                "submitted_on": "",
                "effective_on": "",
                "payer_provider_id": "",
                "next_follow_up": "",
                "note": "",
                "history": [],
            }
            row["enrollments"][key] = current
        changes: dict[str, Any] = {}
        for field, value in (
            ("status", item["status"]),
            ("submitted_on", item["submitted_on"]),
        ):
            if current.get(field) != value:
                changes[field] = {"old": current.get(field) or "", "new": value}
            current[field] = value
        current["updated_by"] = actor
        current["updated_at"] = when
        if changes:
            current.setdefault("history", []).append(
                {"at": when, "by": actor, "source": "import", "changes": changes}
            )

    def export_texts(self, practice_id: str, *, include_secrets: bool) -> dict[str, str]:
        _, row = self._load_practice(practice_id)
        payers = [item for item in row["payers"].values() if isinstance(item, dict) and not item.get("archived")]
        subjects = [item for item in row["subjects"].values() if isinstance(item, dict) and not item.get("archived")]
        payers.sort(key=lambda item: str(item.get("name") or "").casefold())
        subjects.sort(key=lambda item: (0 if item.get("kind") == "practice" else 1, str(item.get("name") or "").casefold()))
        payer_lines = [",".join(PAYER_HEADERS_EXTENDED)]
        for payer in payers:
            network = str(payer.get("practice_network") or "unknown")
            if network not in PRACTICE_NETWORKS:
                network = "unknown"
            payer_lines.append(
                ",".join(
                    [
                        _csv(payer.get("name")),
                        _csv("; ".join(payer.get("family_members") or [])),
                        _csv(payer.get("type")),
                        _csv("; ".join(payer.get("accepts_licenses") or [])),
                        _csv(payer.get("notes")),
                        _csv(payer.get("electronic_payer_id")),
                        _csv(network),
                        _csv(payer.get("practice_network_note")),
                    ]
                )
            )
        people_header = "subject,kind,license_type,npi,tin,license_number,caqh_id,hire_date,device"
        people_lines = []
        if not include_secrets:
            people_lines.append(
                "# npi, tin, license_number, and caqh_id were withheld"
            )
        people_lines.append(people_header)
        for subject in subjects:
            def secret(field: str, person: dict[str, Any] = subject) -> str:
                raw = str(person.get(field) or "")
                return raw if include_secrets else ""

            people_lines.append(
                ",".join(
                    [
                        _csv(subject.get("name")),
                        _csv(subject.get("kind")),
                        _csv(subject.get("license_type")),
                        _csv(secret("npi")),
                        _csv(secret("tin")),
                        _csv(secret("license_number")),
                        _csv(secret("caqh_id")),
                        _csv(subject.get("hire_date")),
                        _csv(subject.get("device")),
                    ]
                )
            )
        grid = ["payer," + ",".join(_csv(item.get("name")) for item in subjects)]
        for payer in payers:
            values = [_csv(payer.get("name"))]
            for subject in subjects:
                key = f"{subject['id']}|{payer['id']}"
                enrollment = row["enrollments"].get(key) or {}
                values.append(_csv(_grid_cell(enrollment)))
            grid.append(",".join(values))
        return {
            "payers": "\n".join(payer_lines) + "\n",
            "people": "\n".join(people_lines) + "\n",
            "grid": "\n".join(grid) + "\n",
        }


def _date_or_blank(value: str) -> str:
    return parse_calendar_date(value)


def _same_enrollment_value(old: Any, new: Any) -> bool:
    if isinstance(new, bool):
        return old is new
    return ("" if old is None else old) == new


def _enrollment_dates(body: dict[str, Any], *, status: str, note: str) -> dict[str, Any]:
    """Normalize the dates the form showed. An empty field is stored empty."""
    updated: dict[str, Any] = {
        "status": status,
        "submitted_on": parse_calendar_date(str(body.get("submitted_on") or "")),
        "effective_on": parse_calendar_date(str(body.get("effective_on") or "")),
        "note": note.strip(),
    }
    if "has_expiration" not in body:
        updated["next_follow_up"] = parse_calendar_date(str(body.get("next_follow_up") or ""))
        return updated
    if body.get("has_expiration") is None:
        raise ValueError("Choose whether credentials expire.")
    has_exp = bool(body.get("has_expiration"))
    if not has_exp:
        updated["has_expiration"] = False
        updated["expires_on"] = ""
        updated["next_follow_up"] = ""
        return updated
    expires_on = parse_calendar_date(str(body.get("expires_on") or ""))
    if not expires_on:
        raise ValueError("Enter an expiration date. " + DATE_HINT)
    follow_raw = str(body.get("next_follow_up") or "").strip()
    follow_on = parse_calendar_date(follow_raw) if follow_raw else ""
    if not follow_on:
        follow_on = shift_calendar_date(expires_on, -90)
    updated["has_expiration"] = True
    updated["expires_on"] = expires_on
    updated["next_follow_up"] = follow_on
    return updated


def _enrollment_saved(enrollment: dict[str, Any]) -> bool:
    if not enrollment:
        return False
    if enrollment.get("updated_at"):
        return True
    if isinstance(enrollment.get("has_expiration"), bool):
        return True
    status = str(enrollment.get("status") or "")
    if status and status != "unknown":
        return True
    for key in ("submitted_on", "effective_on", "expires_on", "next_follow_up", "note", "payer_provider_id"):
        if str(enrollment.get(key) or "").strip():
            return True
    return False


def resolved_has_expiration(enrollment: dict[str, Any]) -> Optional[bool]:
    """Choice for the editor. Does not write the record.

    A stored expiration date means credentials expire. A saved enrollment with
    no expiration date means they do not. A cell nobody has saved yet is unset
    so a payer default can pre-fill it.
    """
    flag = enrollment.get("has_expiration", None)
    if isinstance(flag, bool):
        return flag
    if calendar_date(str(enrollment.get("expires_on") or "")) is not None:
        return True
    if _enrollment_saved(enrollment):
        return False
    return None


def expiration_day(enrollment: dict[str, Any]):
    """Expiration date that may generate renewal tasks. None when it does not apply."""
    if enrollment.get("has_expiration") is False:
        return None
    return calendar_date(str(enrollment.get("expires_on") or ""))


def _csv(value: Any) -> str:
    text = "" if value is None else str(value)
    if any(ch in text for ch in [",", '"', "\n"]):
        return '"' + text.replace('"', '""') + '"'
    return text


def _grid_cell(enrollment: dict[str, Any]) -> str:
    status = str(enrollment.get("status") or "unknown")
    if status == "in_network":
        return "Y"
    if status == "not_eligible":
        return "X"
    if status == "needs_review":
        return "?"
    if status == "pending":
        return str(enrollment.get("submitted_on") or "")
    return ""


def _public_subject(row: dict[str, Any]) -> dict[str, Any]:
    raw_clocks = row.get("clocks") if isinstance(row.get("clocks"), dict) else {}
    return {
        "id": row.get("id") or "",
        "name": row.get("name") or "",
        "kind": row.get("kind") or "",
        "license_type": row.get("license_type") or "",
        "hire_date": row.get("hire_date") or "",
        "device": row.get("device") or "",
        "license_state": row.get("license_state") or "",
        "license_expires_on": row.get("license_expires_on") or "",
        "caqh_attested_on": row.get("caqh_attested_on") or "",
        "supervisor_id": row.get("supervisor_id") or "",
        "legal_name": row.get("legal_name") or "",
        "service_address": row.get("service_address") or "",
        "promise_specialty": row.get("promise_specialty") or "",
        "group_assignment": row.get("group_assignment") or "",
        "active": bool(row.get("active", True)),
        "archived": bool(row.get("archived")),
        "clinician_id": row.get("clinician_id") or "",
        "specialties": [str(item) for item in (row.get("specialties") or []) if str(item).strip()],
        "clocks": {str(key): str(value) for key, value in raw_clocks.items()},
        "npi_masked": mask_secret(str(row.get("npi") or "")),
        "tin_masked": mask_secret(str(row.get("tin") or "")),
        "license_number_masked": mask_secret(str(row.get("license_number") or "")),
        "caqh_id_masked": mask_secret(str(row.get("caqh_id") or "")),
        "taxonomy_masked": mask_secret(str(row.get("taxonomy") or "")),
        "promise_id_masked": mask_secret(str(row.get("promise_id") or "")),
        "history": _public_history(row.get("history") or []),
    }


def _public_payer(row: dict[str, Any]) -> dict[str, Any]:
    flag = row.get("credentials_expire", None)
    try:
        interval = int(row.get("follow_up_days") or 14)
    except (TypeError, ValueError):
        interval = 14
    if interval <= 0:
        interval = 14
    try:
        recredential = int(row.get("recredential_days") or 0)
    except (TypeError, ValueError):
        recredential = 0
    if recredential < 0:
        recredential = 0
    return {
        "id": row.get("id") or "",
        "name": row.get("name") or "",
        "type": row.get("type") or "",
        "family_members": list(row.get("family_members") or []),
        "accepts_licenses": list(row.get("accepts_licenses") or []),
        "notes": row.get("notes") or "",
        "parent_payer": row.get("parent_payer") or "",
        "counties": list(row.get("counties") or []),
        "archived": bool(row.get("archived")),
        "credentials_expire": flag if isinstance(flag, bool) else None,
        "follow_up_days": interval,
        "recredential_days": recredential,
        "electronic_payer_id": str(row.get("electronic_payer_id") or "").strip(),
        "practice_network": _practice_network(row.get("practice_network"), strict=False),
        "practice_network_note": str(row.get("practice_network_note") or "").strip(),
        "billing_program": str(row.get("billing_program") or ""),
        "aliases": [str(item).strip() for item in (row.get("aliases") or []) if str(item).strip()],
        "merged_into": str(row.get("merged_into") or ""),
    }


def _practice_network(value: Any, *, strict: bool = True) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "unknown"
    if text not in PRACTICE_NETWORKS:
        if strict:
            raise ValueError("Practice network is not one of the allowed values.")
        return "unknown"
    return text


def _public_history(events: list[Any]) -> list[dict[str, Any]]:
    """Keep the stored change object and add a display line. Do not rewrite history."""
    out = []
    for event in events:
        if not isinstance(event, dict):
            continue
        changes = event.get("changes") or {}
        if not isinstance(changes, dict):
            changes = {}
        out.append(
            {
                "at": event.get("at") or "",
                "by": event.get("by") or "",
                "source": event.get("source") or "",
                "changes": changes,
                "line": format_history_line(event),
            }
        )
    return out


def _application_follow_up(enrollment: dict[str, Any], payer: dict[str, Any]) -> str:
    """Pending-application follow-up. Submitted date plus the payer interval."""
    status = str(enrollment.get("status") or "")
    if status not in {"pending", "submitted"}:
        return ""
    day = calendar_date(str(enrollment.get("submitted_on") or ""))
    if day is None:
        return ""
    try:
        interval = int(payer.get("follow_up_days") or 14)
    except (TypeError, ValueError):
        interval = 14
    if interval <= 0:
        interval = 14
    return (day + timedelta(days=interval)).isoformat()


def _expiration_follow_up(enrollment: dict[str, Any]) -> str:
    if expiration_day(enrollment) is None:
        return ""
    day = calendar_date(str(enrollment.get("next_follow_up") or ""))
    return "" if day is None else day.isoformat()


def _follow_up_is_overdue(day: str) -> bool:
    due = calendar_date(day)
    if due is None:
        return False
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("America/New_York")).date()
    return due < today


def _public_cell(row: dict[str, Any], subject: dict[str, Any], payer: dict[str, Any]) -> dict[str, Any]:
    key = f"{subject['id']}|{payer['id']}"
    enrollment = row["enrollments"].get(key) or {}
    reason = license_conflict(payer, subject)
    status = str(enrollment.get("status") or "unknown")
    application = _application_follow_up(enrollment, payer)
    if application:
        follow_on = application
    elif expiration_day(enrollment) is not None:
        follow_on = _expiration_follow_up(enrollment)
    else:
        follow_on = ""
    follow_overdue = _follow_up_is_overdue(follow_on)
    blank = status in {"", "unknown"}
    confirmed = status == "not_eligible"
    if reason and blank:
        display = "suggested"
    elif reason and not confirmed:
        display = "warning"
    else:
        display = "plain"
    return {
        "subject_id": subject["id"],
        "payer_id": payer["id"],
        "status": status,
        "submitted_on": enrollment.get("submitted_on") or "",
        "effective_on": enrollment.get("effective_on") or "",
        "expires_on": enrollment.get("expires_on") or "",
        "has_expiration": resolved_has_expiration(enrollment),
        "enrollment_saved": _enrollment_saved(enrollment),
        "next_follow_up": enrollment.get("next_follow_up") or "",
        "application_follow_up": application,
        "note": enrollment.get("note") or "",
        "payer_provider_id_masked": mask_secret(str(enrollment.get("payer_provider_id") or "")),
        "updated_by": enrollment.get("updated_by") or "",
        "updated_at": enrollment.get("updated_at") or "",
        "suggestion_reason": reason if blank else "",
        "license_warning": reason if reason and not blank and not confirmed else "",
        "display": "warning" if follow_overdue and display == "plain" else display,
        "follow_up_on": follow_on,
        "follow_up_overdue": follow_overdue,
        "history": _public_history(enrollment.get("history") or []),
    }


credentialing_store = CredentialingStore()
