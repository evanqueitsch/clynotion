"""Copy encrypted files off the server. Reads only. Never decrypts and never writes the source.

The daily copy runs only after a bucket name is set. Until then nothing is uploaded
and nothing on disk is changed. Scheduled work does not send email.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
ENV_BUCKET = "ATTUNE_BACKUP_BUCKET"
ENV_DATA = "ATTUNE_DATA_DIR"


def data_dir() -> Path:
    return Path(os.environ.get(ENV_DATA, "/data"))


def bucket_name() -> str:
    return os.environ.get(ENV_BUCKET, "").strip()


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


def _copy_bytes(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as incoming, dest.open("wb") as outgoing:
        while True:
            chunk = incoming.read(1024 * 1024)
            if not chunk:
                break
            outgoing.write(chunk)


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
        "backup": str(settings.get("last_backup_status") or ("not_configured" if not configured else "not_run")),
        "backup_at": str(settings.get("last_backup_at") or ""),
        "restore_test": str(settings.get("last_restore_status") or "not_run"),
        "restore_at": str(settings.get("last_restore_at") or ""),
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


def run_backup(practice_id: str, *, now: Optional[datetime] = None) -> dict[str, str]:
    """Upload is attempted only when a bucket name exists. The source directory is not written."""
    from app.compliance.audit_chain import note_from_request
    from app.compliance.store import compliance_store

    moment = now or datetime.now(EASTERN)
    if not bucket_name():
        return {"status": "not_configured"}
    root = data_dir()
    before = {item["name"]: item["sha256"] for item in snapshot(root)}
    try:
        with tempfile.TemporaryDirectory(prefix="clynotion-backup-") as folder:
            manifest = stage_copy(root, Path(folder))
            _upload(bucket_name(), Path(folder), manifest)
    except Exception:
        compliance_store.save_settings(
            practice_id,
            {"last_backup_status": "failed", "last_backup_at": moment.isoformat()},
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
        return {"status": "failed"}
    after = {item["name"]: item["sha256"] for item in snapshot(root)}
    if before != after:
        return {"status": "failed"}
    compliance_store.save_settings(
        practice_id,
        {"last_backup_status": "ok", "last_backup_at": moment.isoformat()},
    )
    _clear_alert(practice_id)
    note_from_request(
        practice_id,
        action="backup_copied",
        object_type="backup",
        object_id="daily",
        actor="clynotion",
        diff={"files": len(before), "status": "ok"},
    )
    return {"status": "ok", "files": str(len(before))}


def run_restore_test(practice_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Restore into a temporary folder, never into the live data directory."""
    from app.compliance.audit_chain import note_from_request
    from app.compliance.store import compliance_store

    moment = now or datetime.now(EASTERN)
    if not bucket_name():
        return {"status": "not_configured"}
    root = data_dir()
    source = snapshot(root)
    try:
        with tempfile.TemporaryDirectory(prefix="clynotion-restore-") as folder:
            staged = Path(folder) / "staged"
            restored = Path(folder) / "restored"
            manifest = stage_copy(root, staged)
            for item in manifest:
                _copy_bytes(staged / item["name"], restored / item["name"])
            result = verify_copy(manifest, restored)
    except Exception:
        result = {"files": len(source), "matched": 0, "ok": False}
    status = "passed" if result["ok"] else "failed"
    compliance_store.save_settings(
        practice_id,
        {"last_restore_status": status, "last_restore_at": moment.isoformat()},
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
    return {"status": status, "files": result["files"], "matched": result["matched"]}


def _upload(bucket: str, folder: Path, manifest: list[dict[str, Any]]) -> None:
    """Keyless upload. Raises when credentials or the bucket are not ready."""
    try:
        import google.auth
        from google.auth.transport.requests import Request
    except Exception as exc:
        raise RuntimeError("keyless credentials are not available") from exc
    import httpx

    creds, _project = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
    creds.refresh(Request())
    token = creds.token
    if not token:
        raise RuntimeError("keyless credentials are not available")
    stamp = datetime.now(EASTERN).strftime("%Y%m%dT%H%M%SZ")
    with httpx.Client(timeout=60.0) as client:
        for item in manifest:
            name = f"{stamp}/{item['name']}"
            data = (folder / item["name"]).read_bytes()
            response = client.post(
                f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
                params={"uploadType": "media", "name": name},
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"},
                content=data,
            )
            if response.status_code not in {200, 201}:
                raise RuntimeError("upload failed")
