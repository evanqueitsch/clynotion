"""Off-server backup copies. The source file is only read."""

from __future__ import annotations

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
