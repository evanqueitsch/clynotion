"""Off-server backup copies. The source file is only read."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.backups import snapshot, stage_copy, verify_copy
from app.main import app

client = TestClient(app)


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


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


def test_restore_test_does_nothing_until_a_bucket_is_set() -> None:
    response = client.post("/compliance/restore-test", headers=_alice())
    assert response.status_code == 400
    assert "not set up" in response.json()["detail"]
    health = client.get("/health").json()
    assert health["backup"] == "not_configured"
    assert health["restore_test"] == "not_run"
    page = open("app/static/compliance.js", encoding="utf-8").read()
    assert "Run restore test" in page
