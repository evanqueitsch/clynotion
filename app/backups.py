"""Copy encrypted files off the server. Reads only. Never decrypts for upload and never writes the source.

The daily copy runs only after a bucket name is set. Each upload uses a new object
name. Nothing is deleted or overwritten. Scheduled work does not send email.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
ENV_BUCKET = "ATTUNE_BACKUP_BUCKET"
ENV_DATA = "ATTUNE_DATA_DIR"
ENV_OIDC_AUDIENCE = "ATTUNE_BACKUP_OIDC_AUDIENCE"
ENV_WIF_AUDIENCE = "ATTUNE_BACKUP_WIF_AUDIENCE"
ENV_TOKEN_URL = "ATTUNE_BACKUP_TOKEN_URL"
ENV_IMPERSONATION_URL = "ATTUNE_BACKUP_IMPERSONATION_URL"
# Not secrets. The Fly machine exchanges its OIDC token for a short-lived
# token of the backup service account. That account cannot delete or overwrite.
DEFAULT_OIDC_AUDIENCE = "https://fly.io/evan-queitsch"
DEFAULT_WIF_AUDIENCE = (
    "//iam.googleapis.com/projects/610340555869/locations/global/"
    "workloadIdentityPools/fly-io/providers/fly-clynotion"
)
DEFAULT_TOKEN_URL = "https://sts.googleapis.com/v1/token"
DEFAULT_IMPERSONATION_URL = (
    "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
    "clynotion-backup@attune-clynotion.iam.gserviceaccount.com:generateAccessToken"
)
FLY_API_SOCKET = "/.fly/api"
GCS_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
_SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
_JWT_TEXT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")


class BackupError(Exception):
    def __init__(self, stage: str, detail: str) -> None:
        self.stage = stage
        self.detail = detail[:240]
        super().__init__(f"{stage}: {self.detail}")


def _redact(text: str) -> str:
    cleaned = _JWT_TEXT.sub("[redacted]", text or "")
    cleaned = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split())[:240]


def _log_stage(stage: str, detail: str) -> None:
    print(f"backup_stage {stage} {_redact(detail)}", flush=True)


def data_dir() -> Path:
    return Path(os.environ.get(ENV_DATA, "/data"))


def bucket_name() -> str:
    return os.environ.get(ENV_BUCKET, "").strip()


def _config(name: str, default: str) -> str:
    return os.environ.get(name, default).strip() or default


def snapshot(root: Path) -> list[dict[str, Any]]:
    """Names, sizes, and checksums. File bytes are not kept."""
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        found.append(
            {
                "name": path.relative_to(root).as_posix(),
                "sha256": digest.hexdigest(),
                "size": size,
            }
        )
    return found


def _include(name: str) -> bool:
    """Skip in-progress writes, old local copies, and runtime tokens."""
    base = name.rsplit("/", 1)[-1]
    if base.endswith(".tmp") or base.endswith(".bak") or base.endswith(".lock") or ".bak-" in base:
        return False
    if base == "workspace_tokens.enc":
        return False
    return True


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _copy_bytes(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as incoming, dest.open("wb") as outgoing:
        while True:
            chunk = incoming.read(1024 * 1024)
            if not chunk:
                break
            outgoing.write(chunk)


def _copy_consistent(src: Path, dest: Path, *, tries: int = 3) -> bool:
    """Copy one file. Retry when the source moves during the read."""
    for _ in range(tries):
        _copy_bytes(src, dest)
        if dest.is_file() and _sha256(src) == _sha256(dest):
            return True
    return False


@contextlib.contextmanager
def _hold_writer_locks():
    """The locks the stores already use when they replace an encrypted file."""
    locks = []
    try:
        from app.compliance.store import _lock as compliance_lock

        locks.append(compliance_lock)
    except Exception:
        pass
    try:
        from app.hiring.engine import _lock as hiring_lock

        locks.append(hiring_lock)
    except Exception:
        pass
    try:
        from app.hr.time_entry import time_store

        locks.append(time_store._thread_lock)
    except Exception:
        pass
    for lock in locks:
        lock.acquire()
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


def snapshot_for_upload(root: Path, dest: Path) -> list[dict[str, Any]]:
    """Copy a stable set of ciphertext files, then hash that copy."""
    if not root.is_dir():
        return []
    with _hold_writer_locks():
        paths = [
            path
            for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink() and _include(path.relative_to(root).as_posix())
        ]
        for path in paths:
            rel = path.relative_to(root).as_posix()
            target = dest / rel
            if _copy_consistent(path, target):
                continue
            if target.exists():
                target.unlink()
            if path.name == "credentialing.enc":
                raise BackupError("copy", "credentialing.enc changed while it was being read")
            _log_stage("copy", f"skipped {rel}")
    return snapshot(dest)


def stage_copy(root: Path, dest: Path) -> list[dict[str, Any]]:
    """Copy encrypted files into another folder. The source bytes stay put."""
    manifest = snapshot(root)
    for item in manifest:
        _copy_bytes(root / item["name"], dest / item["name"])
    return manifest


def verify_copy(manifest: list[dict[str, Any]], dest: Path) -> dict[str, Any]:
    again = {item["name"]: item for item in snapshot(dest)}
    mismatches = []
    for item in manifest:
        found = again.get(item["name"])
        if found is None or found["sha256"] != item["sha256"] or found["size"] != item["size"]:
            mismatches.append(item["name"])
    return {
        "files": len(manifest),
        "matched": len(manifest) - len(mismatches),
        "ok": not mismatches and bool(manifest),
    }


def backup_status(practice_id: str) -> dict[str, str]:
    from app.compliance.store import compliance_store

    settings = compliance_store.settings(practice_id)
    configured = bool(bucket_name())
    return {
        "backup": str(settings.get("last_backup_status") or ("not_configured" if not configured else "configured")),
        "backup_at": str(settings.get("last_backup_at") or ""),
        "backup_detail": str(settings.get("last_backup_detail") or ""),
        "restore_test": str(settings.get("last_restore_status") or "not_run"),
        "restore_at": str(settings.get("last_restore_at") or ""),
        "restore_detail": str(settings.get("last_restore_detail") or ""),
    }


def _alert(practice_id: str, title: str) -> None:
    from app.platform.due import due_engine

    due_engine.upsert(
        practice_id=practice_id,
        domain="credentialing",
        source="backup-copy",
        title=title,
        owner_user_id="billing",
        due_at=datetime.now(EASTERN).isoformat(),
        href="/#settings",
        source_ref="backup",
        status="open",
    )


def _clear_alert(practice_id: str) -> None:
    from app.platform.due import due_engine

    due_engine.complete(practice_id=practice_id, source="backup-copy", source_ref="backup")


def _remember_backup_failure(practice_id: str, moment: datetime, detail: str) -> dict[str, str]:
    from app.compliance.audit_chain import note_from_request
    from app.compliance.store import compliance_store

    reason = _redact(detail) or "Backup copy did not finish."
    compliance_store.save_settings(
        practice_id,
        {
            "last_backup_status": "failed",
            "last_backup_at": moment.isoformat(),
            "last_backup_detail": reason,
        },
    )
    _alert(practice_id, "Backup copy failed. Open Settings. No email was sent.")
    note_from_request(
        practice_id,
        action="backup_failed",
        object_type="backup",
        object_id="daily",
        actor="clynotion",
        diff={"status": "failed"},
    )
    return {"status": "failed", "detail": reason}


def run_backup(practice_id: str, *, now: Optional[datetime] = None) -> dict[str, str]:
    """Upload is attempted only when a bucket name exists. The source directory is not written."""
    from app.compliance.audit_chain import note_from_request
    from app.compliance.store import compliance_store

    moment = now or datetime.now(EASTERN)
    if not bucket_name():
        return {"status": "not_configured"}
    root = data_dir()
    try:
        with tempfile.TemporaryDirectory(prefix="clynotion-backup-") as folder:
            manifest = snapshot_for_upload(root, Path(folder))
            if not manifest:
                return _remember_backup_failure(practice_id, moment, "copy: no files to copy")
            uploaded = _upload(bucket_name(), Path(folder), manifest)
    except BackupError as exc:
        return _remember_backup_failure(practice_id, moment, f"{exc.stage}: {exc.detail}")
    except Exception as exc:
        _log_stage("copy", str(exc))
        return _remember_backup_failure(practice_id, moment, f"copy: {_redact(str(exc))}")
    compliance_store.save_settings(
        practice_id,
        {
            "last_backup_status": "ok",
            "last_backup_at": moment.isoformat(),
            "last_backup_detail": "Copied encrypted files.",
        },
    )
    _clear_alert(practice_id)
    note_from_request(
        practice_id,
        action="backup_copied",
        object_type="backup",
        object_id="daily",
        actor="clynotion",
        diff={"files": uploaded["files"], "status": "ok"},
    )
    return {"status": "ok", **uploaded}


def run_restore_test(practice_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Download the latest copy into a temporary folder. Never writes the live data directory."""
    from app.compliance.audit_chain import note_from_request
    from app.compliance.store import compliance_store

    moment = now or datetime.now(EASTERN)
    if not bucket_name():
        return {"status": "not_configured"}
    root = data_dir()
    detail = ""
    try:
        with tempfile.TemporaryDirectory(prefix="clynotion-restore-") as folder:
            restored = Path(folder) / "restored"
            _download_latest(bucket_name(), restored)
            result = _verify_download(restored)
            if result["ok"]:
                detail = "Checksums matched."
            else:
                detail = str(result.get("detail") or "The downloaded copy did not match its checksums.")
    except BackupError as exc:
        result = {"files": 0, "matched": 0, "ok": False, "decrypted": 0}
        detail = exc.detail
    except Exception as exc:
        _log_stage("restore", str(exc))
        result = {"files": 0, "matched": 0, "ok": False, "decrypted": 0}
        detail = _redact(str(exc)) or "Restore test failed."
    status = "passed" if result["ok"] else "failed"
    compliance_store.save_settings(
        practice_id,
        {
            "last_restore_status": status,
            "last_restore_at": moment.isoformat(),
            "last_restore_detail": detail,
        },
    )
    if status == "failed":
        _alert(practice_id, "Backup restore test failed. Open Settings. No email was sent.")
    note_from_request(
        practice_id,
        action="restore_test",
        object_type="backup",
        object_id="quarterly",
        actor="clynotion",
        diff={"files": result["files"], "matched": result["matched"], "status": status},
    )
    return {"status": status, "files": result["files"], "matched": result["matched"], "detail": detail}


def _object_prefix(moment: datetime) -> str:
    stamp = moment.strftime("%Y%m%dT%H%M%S%f")
    return f"{stamp}-{uuid.uuid4().hex[:12]}"


def _upload(bucket: str, folder: Path, manifest: list[dict[str, Any]]) -> dict[str, str]:
    """Upload ciphertext first. The manifest is the hash of those exact bytes, written last."""
    token = _access_token()
    prefix = _object_prefix(datetime.now(EASTERN))
    total = 0
    recorded: list[dict[str, Any]] = []
    for item in manifest:
        data = (folder / item["name"]).read_bytes()
        total += len(data)
        recorded.append(
            {"name": item["name"], "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        )
        _put_object(bucket, token, f"{prefix}/{item['name']}", data)
    body = json.dumps({"files": recorded}, sort_keys=True).encode("utf-8")
    _put_object(bucket, token, f"{prefix}/manifest.json", body)
    return {"files": str(len(recorded)), "bytes": str(total), "prefix": prefix, "manifest": "present"}


def _put_object(bucket: str, token: str, name: str, data: bytes) -> None:
    response = _gcs_request(
        "POST",
        f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
        token=token,
        params={"uploadType": "media", "name": name, "ifGenerationMatch": "0"},
        content=data,
        content_type="application/octet-stream",
    )
    if response.status_code not in {200, 201}:
        detail = f"HTTP {response.status_code} {_google_message(response)}"
        _log_stage("upload", detail)
        raise BackupError("upload", detail)


def verify_recent_copies(limit: int = 2) -> list[dict[str, str]]:
    """Check complete copies in a temp folder. Does not write /data or the status record."""
    token = _access_token()
    items = _list_objects(bucket_name(), token)
    prefixes = []
    seen = set()
    for item in items:
        name = str(item.get("name") or "")
        if not name.endswith("/manifest.json"):
            continue
        prefix = name[: -len("/manifest.json")]
        if prefix and "/" not in prefix and prefix not in seen:
            seen.add(prefix)
            prefixes.append(prefix)
    prefixes.sort()
    reports = []
    for prefix in prefixes[-limit:]:
        with tempfile.TemporaryDirectory(prefix="clynotion-restore-") as folder:
            restored = Path(folder) / "restored"
            _download_prefix(bucket_name(), token, items, prefix, restored)
            result = _verify_download(restored)
        reports.append(
            {
                "prefix": prefix,
                "status": "passed" if result["ok"] else "failed",
                "files": str(result["files"]),
                "matched": str(result["matched"]),
                "detail": str(result.get("detail") or "Checksums matched."),
            }
        )
    return reports


def _download_prefix(bucket: str, token: str, items: list[dict[str, Any]], prefix: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for item in items:
        name = str(item.get("name") or "")
        if not name.startswith(prefix + "/"):
            continue
        relative = name[len(prefix) + 1 :]
        if not relative or relative.endswith("/"):
            continue
        quoted = quote(name, safe="")
        response = _gcs_request(
            "GET",
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quoted}",
            token=token,
            params={"alt": "media"},
        )
        if response.status_code != 200:
            detail = f"HTTP {response.status_code} {_google_message(response)}"
            _log_stage("download", detail)
            raise BackupError("download", detail)
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_raw_bytes(response))


def _download_latest(bucket: str, dest: Path) -> None:
    token = _access_token()
    items = _list_objects(bucket, token)
    prefix = _latest_prefix(items)
    if not prefix:
        raise BackupError("restore", "No backup copy is in the bucket yet.")
    _download_prefix(bucket, token, items, prefix, dest)


def _list_objects(bucket: str, token: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = ""
    while True:
        params = {"maxResults": "1000"}
        if page:
            params["pageToken"] = page
        response = _gcs_request(
            "GET",
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/o",
            token=token,
            params=params,
        )
        if response.status_code == 404:
            return []
        if response.status_code != 200:
            detail = f"HTTP {response.status_code} {_google_message(response)}"
            _log_stage("list", detail)
            raise BackupError("list", detail)
        body = response.json()
        items.extend(body.get("items") or [])
        page = str(body.get("nextPageToken") or "")
        if not page:
            return items


def _latest_prefix(items: list[dict[str, Any]]) -> str:
    """Newest complete copy. Prefixes are fixed-width timestamps, so name order is time order."""
    complete = []
    for item in items:
        name = str(item.get("name") or "")
        if not name.endswith("/manifest.json"):
            continue
        prefix = name[: -len("/manifest.json")]
        if prefix and "/" not in prefix:
            complete.append(prefix)
    if not complete:
        return ""
    return max(complete)


def _verify_download(folder: Path) -> dict[str, Any]:
    """Hash-check the downloaded ciphertext. Decrypt only in memory, then discard it."""
    from app.crypto import decrypt_utf8

    manifest_path = folder / "manifest.json"
    if not manifest_path.is_file():
        return {"files": 0, "matched": 0, "ok": False, "decrypted": 0}
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = list(payload.get("files") or [])
    matched = 0
    decrypted = 0
    mismatches: list[str] = []
    for item in files:
        name = str(item.get("name") or "")
        expected_hash = str(item.get("sha256") or "")
        raw_size = item.get("size")
        expected_size = -1 if raw_size is None or raw_size == "" else int(raw_size)
        path = folder / name
        if not path.is_file() or path.is_symlink():
            mismatches.append(f"{name} missing expected {expected_size} {expected_hash[:8]}")
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest == expected_hash and len(data) == expected_size:
            matched += 1
            if path.name == "credentialing.enc":
                decrypt_utf8(data)
                decrypted += 1
        else:
            mismatches.append(
                f"{name} expected {expected_size} {expected_hash[:8]} actual {len(data)} {digest[:8]}"
            )
        del data
    detail = ""
    if mismatches:
        detail = "Checksum mismatch: " + "; ".join(mismatches)
        detail = detail[:500]
    return {
        "files": len(files),
        "matched": matched,
        "ok": bool(files) and not mismatches,
        "decrypted": decrypted,
        "detail": detail,
    }


def _gcs_request(
    method: str,
    url: str,
    *,
    token: str,
    params: Optional[dict[str, str]] = None,
    content: Optional[bytes] = None,
    content_type: Optional[str] = None,
) -> Any:
    import httpx

    if method.upper() == "DELETE":
        raise RuntimeError("backup storage cannot delete objects")
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    if content_type:
        headers["Content-Type"] = content_type
    with httpx.Client(timeout=120.0) as client:
        request = client.build_request(method, url, params=params, headers=headers, content=content)
        response = client.send(request, stream=True)
        try:
            raw = b"".join(response.iter_raw())
            status = response.status_code
        finally:
            response.close()
    return _RawBody(status, raw)


class _RawBody:
    """Bytes as stored. No gzip or charset decoding."""

    def __init__(self, status: int, raw: bytes) -> None:
        self.status_code = status
        self.content = raw

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def _raw_bytes(response: Any) -> bytes:
    content = getattr(response, "content", b"")
    return content if isinstance(content, bytes) else bytes(content)


def _google_message(response: Any) -> str:
    text = ""
    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("status") or "")
        elif isinstance(err, str):
            text = err
        text = text or str(body.get("error_description") or "")
    if not text:
        raw = getattr(response, "text", "") or ""
        text = raw[:200]
    return _redact(text)


def _access_token(scopes: Optional[list[str]] = None) -> str:
    """Exchange the Fly machine identity for a short-lived token. The token is not logged."""
    try:
        from google.auth import identity_pool
        from google.auth.transport.requests import Request
    except Exception as exc:
        _log_stage("library", str(exc))
        raise BackupError("library", _redact(str(exc)) or "keyless credentials are not available") from exc

    class _FlySupplier(identity_pool.SubjectTokenSupplier):
        def get_subject_token(self, context: Any, request: Any) -> str:
            del context, request
            return _fly_oidc_token(_config(ENV_OIDC_AUDIENCE, DEFAULT_OIDC_AUDIENCE))

    creds = identity_pool.Credentials(
        audience=_config(ENV_WIF_AUDIENCE, DEFAULT_WIF_AUDIENCE),
        subject_token_type=_SUBJECT_TOKEN_TYPE,
        token_url=_config(ENV_TOKEN_URL, DEFAULT_TOKEN_URL),
        subject_token_supplier=_FlySupplier(),
        service_account_impersonation_url=_config(ENV_IMPERSONATION_URL, DEFAULT_IMPERSONATION_URL),
        scopes=list(scopes or [GCS_SCOPE]),
    )
    try:
        creds.refresh(Request())
    except BackupError:
        raise
    except Exception as exc:
        current: Optional[BaseException] = exc
        while current is not None:
            if isinstance(current, BackupError):
                raise current
            current = current.__cause__ or current.__context__
        message = _redact(str(exc))
        stage = "impersonation" if "iamcredentials.googleapis.com" in message else "sts"
        _log_stage(stage, message)
        raise BackupError(stage, f"{stage} {message}") from exc
    token = creds.token
    if not token:
        _log_stage("sts", "no access token")
        raise BackupError("sts", "no access token")
    return str(token)


def auth_probe() -> dict[str, str]:
    """OIDC, STS, and impersonation only. Does not upload. The result contains no token."""
    try:
        _access_token()
    except BackupError as exc:
        return {"ok": "false", "stage": exc.stage, "detail": exc.detail}
    return {"ok": "true", "stage": "impersonation", "detail": "token issued"}


def _fly_oidc_token(audience: str) -> str:
    import httpx

    try:
        transport = httpx.HTTPTransport(uds=FLY_API_SOCKET)
        with httpx.Client(transport=transport, base_url="http://localhost", timeout=10.0) as client:
            response = client.post("/v1/tokens/oidc", json={"aud": audience})
    except Exception as exc:
        _log_stage("oidc", str(exc))
        raise BackupError("oidc", f"socket {_redact(str(exc))}") from exc
    if response.status_code != 200:
        detail = f"HTTP {response.status_code} {_google_message(response)}"
        _log_stage("oidc", detail)
        raise BackupError("oidc", detail)
    text = response.text.strip().strip('"')
    if text.startswith("{"):
        try:
            body = response.json()
        except Exception as exc:
            _log_stage("oidc", "unreadable response")
            raise BackupError("oidc", "unreadable response") from exc
        text = str(body.get("token") or "").strip()
    if not text or text.count(".") < 2:
        _log_stage("oidc", "response was not a token")
        raise BackupError("oidc", "response was not a token")
    return text
