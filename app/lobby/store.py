"""Encrypted lobby file. Separate from credentialing.enc.

Stores client IDs, name hashes, devices, and sessions. Never a client name.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.crypto import decrypt_utf8, encrypt_utf8
from app.file_cache import DecryptedFileCache

ENV_PATH = "ATTUNE_LOBBY_DATA_PATH"
ENV_MODE = "ATTUNE_LOBBY_PERSISTENCE"
DEFAULT_PATH = ".attune_data/lobby.enc"

_lock = threading.RLock()


def _path() -> Path:
    return Path((os.environ.get(ENV_PATH) or DEFAULT_PATH).strip())


def _file_mode() -> bool:
    return os.environ.get(ENV_MODE) == "file"


def _empty() -> dict[str, Any]:
    return {"version": 1, "practices": {}}


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:12]


def _practice_blob() -> dict[str, Any]:
    return {
        "hmac_key": secrets.token_hex(32),
        "clients": [],
        "devices": [],
        "pairing": [],
        "sessions": [],
    }


class LobbyStore:
    def __init__(self) -> None:
        self._memory: Optional[dict[str, Any]] = None
        self._file_cache = DecryptedFileCache()

    def reset(self) -> None:
        with _lock:
            self._memory = _empty()
            self._file_cache.clear()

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

    def _practice(self, practice_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        practices = payload.setdefault("practices", {})
        row = practices.get(practice_id)
        if not isinstance(row, dict):
            row = _practice_blob()
            practices[practice_id] = row
        row.setdefault("hmac_key", secrets.token_hex(32))
        for key in ("clients", "devices", "pairing", "sessions"):
            if not isinstance(row.get(key), list):
                row[key] = []
        return row

    def practice_ids(self) -> list[str]:
        with _lock:
            return list(self._read().get("practices") or {})

    def hmac_key(self, practice_id: str) -> bytes:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            self._save(payload)
            return bytes.fromhex(row["hmac_key"])

    def clients(self, practice_id: str) -> list[dict[str, Any]]:
        with _lock:
            row = self._practice(practice_id, self._read())
            return [dict(item) for item in row["clients"]]

    def replace_clients(self, practice_id: str, clients: list[dict[str, Any]]) -> None:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            row["clients"] = clients
            self._save(payload)

    def update_client(self, practice_id: str, client_id: str, **fields: Any) -> Optional[dict[str, Any]]:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            for item in row["clients"]:
                if item.get("client_id") == client_id:
                    item.update(fields)
                    self._save(payload)
                    return dict(item)
            return None

    def sessions(self, practice_id: str) -> list[dict[str, Any]]:
        with _lock:
            row = self._practice(practice_id, self._read())
            return [dict(item) for item in row["sessions"]]

    def add_session(self, practice_id: str, session: dict[str, Any]) -> dict[str, Any]:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            stored = dict(session)
            stored["id"] = stored.get("id") or _new_id("ses-")
            row["sessions"].append(stored)
            self._save(payload)
            return dict(stored)

    def save_sessions(self, practice_id: str, sessions: list[dict[str, Any]]) -> None:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            row["sessions"] = sessions
            self._save(payload)

    def devices(self, practice_id: str) -> list[dict[str, Any]]:
        with _lock:
            row = self._practice(practice_id, self._read())
            return [dict(item) for item in row["devices"]]

    def add_pairing(self, practice_id: str, code: str, name: str, expires: str) -> None:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            row["pairing"] = [item for item in row["pairing"] if item.get("expires", "") > expires[:10]]
            row["pairing"].append({"code": code, "name": name[:80], "expires": expires})
            self._save(payload)

    def consume_pairing(self, code: str) -> Optional[tuple[str, str]]:
        with _lock:
            payload = self._read()
            for practice_id, row in (payload.get("practices") or {}).items():
                if not isinstance(row, dict):
                    continue
                kept = []
                found = None
                for item in row.get("pairing") or []:
                    if item.get("code") == code and found is None:
                        found = (practice_id, str(item.get("name") or "Lobby iPad"))
                    else:
                        kept.append(item)
                if found:
                    row["pairing"] = kept
                    self._save(payload)
                    return found
            return None

    def add_device(self, practice_id: str, name: str, token: str) -> dict[str, Any]:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            device = {
                "id": _new_id("dev-"),
                "name": name[:80] or "Lobby iPad",
                "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_seen": "",
                "revoked": False,
                "attempts": [],
            }
            row["devices"].append(device)
            self._save(payload)
            return dict(device)

    def device_for_token(self, token: str) -> Optional[tuple[str, dict[str, Any]]]:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with _lock:
            payload = self._read()
            for practice_id, row in (payload.get("practices") or {}).items():
                if not isinstance(row, dict):
                    continue
                for device in row.get("devices") or []:
                    if device.get("token_hash") == digest and not device.get("revoked"):
                        return practice_id, dict(device)
            return None

    def touch_device(self, practice_id: str, device_id: str, seen: str, attempts: list[str]) -> None:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            for device in row["devices"]:
                if device.get("id") == device_id:
                    device["last_seen"] = seen
                    device["attempts"] = attempts[-20:]
                    self._save(payload)
                    return

    def revoke_device(self, practice_id: str, device_id: str) -> bool:
        with _lock:
            payload = self._read()
            row = self._practice(practice_id, payload)
            for device in row["devices"]:
                if device.get("id") == device_id:
                    device["revoked"] = True
                    self._save(payload)
                    return True
            return False

    def public_devices(self, practice_id: str) -> list[dict[str, Any]]:
        return [
            {
                "id": item["id"],
                "name": item.get("name") or "",
                "last_seen": item.get("last_seen") or "",
                "revoked": bool(item.get("revoked")),
            }
            for item in self.devices(practice_id)
        ]


lobby_store = LobbyStore()


def client_hmac(key: bytes, first: str, last: str, dob: str) -> str:
    from app.lobby.normalize import normalize_dob, normalize_name

    message = f"{normalize_name(first)}|{normalize_name(last)}|{normalize_dob(dob)}"
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
