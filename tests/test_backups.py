"""Off-server backup copies. The source file is only read."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.backups import _gcs_request, run_backup, run_restore_test, snapshot, stage_copy, verify_copy
from app.crypto import encrypt_utf8
from app.main import app

client = TestClient(app)


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


class _Response:
    def __init__(self, status: int, body: bytes = b"", payload: dict | None = None) -> None:
        self.status_code = status
        self.content = body
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload

    @property
    def text(self) -> str:
        if self.content:
            return self.content.decode()
        return ""


def test_copy_leaves_the_source_bytes_unchanged(tmp_path) -> None:
    source = tmp_path / "data"
    source.mkdir()
    original = source / "credentialing.enc"
    payload = b"encrypted-bytes-not-a-real-record"
    original.write_bytes(payload)
    before = original.read_bytes()
    dest = tmp_path / "offsite"
    manifest = stage_copy(source, dest)
    assert original.read_bytes() == before
    assert manifest[0]["name"] == "credentialing.enc"
    assert (dest / "credentialing.enc").read_bytes() == before
    assert verify_copy(manifest, dest)["ok"] is True


def test_storage_client_refuses_to_delete() -> None:
    with pytest.raises(RuntimeError, match="cannot delete"):
        _gcs_request("DELETE", "https://storage.googleapis.com/storage/v1/b/example/o/old", token="unused")


def test_health_reports_the_bucket_as_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")
    monkeypatch.setattr("app.compliance.store.compliance_store.practices", lambda: [])
    health = client.get("/health").json()
    assert health["backup"] == "configured"
    assert health["restore_test"] == "not_run"


def test_upload_uses_a_new_name_and_restore_reads_a_temp_copy(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")
    monkeypatch.setenv("ATTUNE_DATA_DIR", str(tmp_path))
    original = tmp_path / "credentialing.enc"
    original.write_bytes(encrypt_utf8('{"kind":"synthetic"}'))
    before = original.read_bytes()
    objects: dict[str, bytes] = {}
    updated: dict[str, str] = {}
    clock = {"n": 0}
    methods: list[str] = []

    def fake_token() -> str:
        return "not-a-real-token"

    def fake_gcs(method, url, *, token, params=None, content=None, content_type=None):
        del content_type
        methods.append(method)
        assert method != "DELETE"
        assert token == "not-a-real-token"
        params = params or {}
        if method == "POST":
            assert params.get("ifGenerationMatch") == "0"
            name = params["name"]
            assert name not in objects
            clock["n"] += 1
            objects[name] = bytes(content or b"")
            updated[name] = f"{clock['n']:06d}"
            return _Response(200, payload={})
        if method == "GET" and url.endswith("/o"):
            items = [{"name": name, "updated": updated[name]} for name in objects]
            return _Response(200, payload={"items": items})
        if method == "GET" and "/o/" in url:
            name = unquote(url.split("/o/", 1)[1])
            return _Response(200, body=objects[name])
        raise AssertionError(method)

    monkeypatch.setattr("app.backups._access_token", fake_token)
    monkeypatch.setattr("app.backups._gcs_request", fake_gcs)
    first = run_backup("practice-a")
    second = run_backup("practice-a")
    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert len(objects) == len(set(objects))
    assert len({name.split("/", 1)[0] for name in objects}) == 2
    assert original.read_bytes() == before
    restored = run_restore_test("practice-a")
    assert restored["status"] == "passed"
    assert restored["matched"] == restored["files"] == 1
    assert original.read_bytes() == before
    assert snapshot(tmp_path)[0]["sha256"]
    assert "DELETE" not in methods


def test_upload_failure_is_saved_with_the_storage_error(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")
    monkeypatch.setenv("ATTUNE_DATA_DIR", str(tmp_path))
    (tmp_path / "credentialing.enc").write_bytes(encrypt_utf8('{"kind":"synthetic"}'))

    def fake_gcs(method, url, *, token, params=None, content=None, content_type=None):
        del url, token, params, content, content_type
        assert method != "DELETE"
        return _Response(403, payload={"error": {"message": "Permission denied", "status": "PERMISSION_DENIED"}})

    monkeypatch.setattr("app.backups._access_token", lambda: "not-a-real-token")
    monkeypatch.setattr("app.backups._gcs_request", fake_gcs)
    response = client.post("/compliance/backup", headers=_alice())
    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert "upload" in detail
    assert "403" in detail
    assert "Permission denied" in detail
    assert "eyJ" not in detail
    shown = client.get("/compliance/settings", headers=_alice()).json()["backup_status"]
    assert "Last backup: failed" in shown
    assert "403" in shown
    assert "Permission denied" in shown


def test_restore_without_a_copy_is_refused_and_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")

    def fake_gcs(method, url, *, token, params=None, content=None, content_type=None):
        del token, params, content, content_type
        assert method != "DELETE"
        if method == "GET" and url.endswith("/o"):
            return _Response(200, payload={"items": []})
        raise AssertionError(method)

    monkeypatch.setattr("app.backups._access_token", lambda: "not-a-real-token")
    monkeypatch.setattr("app.backups._gcs_request", fake_gcs)
    response = client.post("/compliance/restore-test", headers=_alice())
    assert response.status_code == 409, response.text
    assert "No backup copy is in the bucket yet." in response.json()["detail"]
    shown = client.get("/compliance/settings", headers=_alice()).json()["backup_status"]
    assert "Last restore test: failed" in shown
    assert "No backup copy is in the bucket yet." in shown
    assert client.get("/health").json()["restore_test"] == "failed"


def test_a_write_during_upload_uses_the_snapshot(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")
    monkeypatch.setenv("ATTUNE_DATA_DIR", str(tmp_path))
    original = b"ciphertext-before-the-upload"
    (tmp_path / "credentialing.enc").write_bytes(encrypt_utf8('{"kind":"synthetic"}'))
    (tmp_path / "notes.enc").write_bytes(original)
    (tmp_path / "notes.enc.tmp").write_bytes(b"partial-write")
    (tmp_path / "workspace_tokens.enc").write_bytes(b"runtime-token")
    stored: dict[str, bytes] = {}
    order: list[str] = []

    def fake_gcs(method, url, *, token, params=None, content=None, content_type=None):
        del url, token, content_type
        assert method == "POST"
        (tmp_path / "notes.enc").write_bytes(b"changed-while-uploading")
        name = (params or {})["name"]
        order.append(name.split("/", 1)[1])
        stored[name] = bytes(content or b"")
        return _Response(200, payload={})

    monkeypatch.setattr("app.backups._access_token", lambda: "not-a-real-token")
    monkeypatch.setattr("app.backups._gcs_request", fake_gcs)
    result = run_backup("practice-a")
    assert result["status"] == "ok", result
    assert result["manifest"] == "present"
    assert order[-1] == "manifest.json"
    uploaded = [value for name, value in stored.items() if name.endswith("/notes.enc")]
    assert uploaded == [original]
    assert "workspace_tokens.enc" not in "".join(order)
    assert ".tmp" not in "".join(order)
    assert (tmp_path / "credentialing.enc").read_bytes()


def test_restore_ignores_a_copy_without_a_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")

    def fake_gcs(method, url, *, token, params=None, content=None, content_type=None):
        del token, params, content, content_type
        if method == "GET" and url.endswith("/o"):
            return _Response(200, payload={"items": [
                {"name": "20260101T000000000000-aaaa/credentialing.enc", "updated": "9"},
            ]})
        raise AssertionError(method)

    monkeypatch.setattr("app.backups._access_token", lambda: "not-a-real-token")
    monkeypatch.setattr("app.backups._gcs_request", fake_gcs)
    response = client.post("/compliance/restore-test", headers=_alice())
    assert response.status_code == 409
    assert "No backup copy is in the bucket yet." in response.json()["detail"]


def test_one_changing_file_is_retried(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.backups import _copy_bytes, snapshot_for_upload

    target = tmp_path / "notes.enc"
    target.write_bytes(b"first-ciphertext")
    calls = {"n": 0}
    real = _copy_bytes

    def flip_once(src, dest):
        real(src, dest)
        if src.name == "notes.enc" and calls["n"] == 0:
            calls["n"] += 1
            src.write_bytes(b"second-ciphertext")

    monkeypatch.setattr("app.backups._copy_bytes", flip_once)
    dest = tmp_path / "snap"
    manifest = snapshot_for_upload(tmp_path, dest)
    assert manifest[0]["name"] == "notes.enc"
    assert (dest / "notes.enc").read_bytes() == b"second-ciphertext"


def test_status_lines_use_plain_eastern_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.compliance.store import compliance_store

    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")
    compliance_store.save_settings(
        "practice-a",
        {
            "last_backup_status": "failed",
            "last_backup_at": "2026-12-03T11:36:08.528848-05:00",
            "last_backup_detail": "copy: source files changed during the copy",
            "last_restore_status": "failed",
            "last_restore_at": "2026-12-03T11:22:00-05:00",
            "last_restore_detail": "No backup copy is in the bucket yet.",
        },
    )
    text = client.get("/compliance/settings", headers=_alice()).json()["backup_status"]
    assert "Last backup: failed (copy: source files changed during the copy) at Dec 3, 2026, 11:36 AM ET." in text
    assert "Last restore test: failed (No backup copy is in the bucket yet.) at Dec 3, 2026, 11:22 AM ET." in text
    assert text.count("\n") >= 2


def test_empty_file_size_zero_matches(tmp_path) -> None:
    from app.backups import _verify_download

    digest = hashlib.sha256(b"").hexdigest()
    (tmp_path / "hr_time.enc.lock").write_bytes(b"")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"files": [{"name": "hr_time.enc.lock", "sha256": digest, "size": 0}]}),
        encoding="utf-8",
    )
    result = _verify_download(tmp_path)
    assert result["ok"] is True
    assert result["matched"] == 1


def test_latest_copy_is_the_newest_manifest_name() -> None:
    from app.backups import _latest_prefix

    chosen = _latest_prefix([
        {"name": "20261203T114207670236-aaaa/manifest.json", "updated": "9"},
        {"name": "20261203T114500000000-bbbb/credentialing.enc", "updated": "1"},
        {"name": "20261203T114500000000-bbbb/manifest.json", "updated": "1"},
        {"name": "20261203T114600000000-cccc/credentialing.enc", "updated": "8"},
    ])
    assert chosen == "20261203T114500000000-bbbb"


def test_manifest_records_the_uploaded_bytes_and_mismatch_names_the_file(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATTUNE_BACKUP_BUCKET", "h4c-clynotion-backups")
    monkeypatch.setenv("ATTUNE_DATA_DIR", str(tmp_path))
    payload = b"ciphertext-for-the-manifest"
    (tmp_path / "credentialing.enc").write_bytes(encrypt_utf8('{"kind":"synthetic"}'))
    (tmp_path / "notes.enc").write_bytes(payload)
    stored: dict[str, bytes] = {}

    def fake_gcs(method, url, *, token, params=None, content=None, content_type=None):
        del token
        assert (params or {}).get("ifGenerationMatch") == "0" or method == "GET"
        assert content_type in {None, "application/octet-stream"}
        if method == "POST":
            stored[(params or {})["name"]] = bytes(content or b"")
            return _Response(200, payload={})
        if method == "GET" and url.endswith("/o"):
            return _Response(200, payload={"items": [
                {"name": name, "updated": name} for name in stored
            ]})
        if method == "GET" and "/o/" in url:
            name = unquote(url.split("/o/", 1)[1])
            body = stored[name]
            if name.endswith("/notes.enc"):
                body = b"not-the-uploaded-bytes"
            return _Response(200, body=body)
        raise AssertionError(method)

    monkeypatch.setattr("app.backups._access_token", lambda: "not-a-real-token")
    monkeypatch.setattr("app.backups._gcs_request", fake_gcs)
    saved = run_backup("practice-a")
    assert saved["status"] == "ok"
    manifest_name = next(name for name in stored if name.endswith("/manifest.json"))
    recorded = json.loads(stored[manifest_name].decode())["files"]
    notes = next(item for item in recorded if item["name"] == "notes.enc")
    assert notes["sha256"] == hashlib.sha256(payload).hexdigest()
    assert notes["size"] == len(payload)
    refused = client.post("/compliance/restore-test", headers=_alice())
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "notes.enc" in detail
    assert f"expected {len(payload)} {notes['sha256'][:8]}" in detail
    assert "actual" in detail
    assert payload.decode() not in detail


def test_google_auth_can_use_the_requests_transport() -> None:
    from google.auth.transport.requests import Request

    assert Request is not None


def test_error_text_does_not_keep_a_token() -> None:
    from app.backups import _redact

    cleaned = _redact("HTTP 400 Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.signature failed")
    assert "eyJ" not in cleaned
    assert "Bearer [redacted]" in cleaned


def test_manual_backup_is_refused_until_a_bucket_is_set() -> None:
    response = client.post("/compliance/backup", headers=_alice())
    assert response.status_code == 400
    assert "not set up" in response.json()["detail"]


def test_restore_test_does_nothing_until_a_bucket_is_set() -> None:
    response = client.post("/compliance/restore-test", headers=_alice())
    assert response.status_code == 400
    assert "not set up" in response.json()["detail"]
    health = client.get("/health").json()
    assert health["backup"] == "not_configured"
    assert health["restore_test"] == "not_run"
    page = open("app/static/compliance.js", encoding="utf-8").read()
    assert "Run restore test" in page
    assert "Run backup now" in page
