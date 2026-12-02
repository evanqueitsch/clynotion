"""Session limits, Workspace refusal, and access revoke. Fake accounts only."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.main import app

client = TestClient(app)


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def test_idle_token_is_refused_and_a_fresh_one_works() -> None:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    stale = issue_token(user, la=int(time.time()) - 16 * 60)
    refused = client.get("/auth/me", headers={"Authorization": f"Bearer {stale}"})
    assert refused.status_code == 401
    assert refused.json()["detail"] == "session expired"
    ok = client.get("/auth/me", headers=_alice())
    assert ok.status_code == 200
    policy = client.get("/auth/session", headers=_alice())
    assert policy.status_code == 200
    assert policy.json()["idle_minutes"] == 15
    assert policy.json()["warn_seconds"] == 60
    assert policy.json()["absolute_seconds"] == 12 * 60 * 60


def test_removed_role_revokes_the_current_token() -> None:
    from app.access.store import access_store

    email = "sample.person@example.com"
    access_store.set_assignment("practice-a", email, "clinician", actor_email="alice@example.com")
    user = User("user-sample", "Sample Person", "practice-a", email)
    token = issue_token(user)
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    access_store.set_assignment("practice-a", email, "", actor_email="alice@example.com")
    refused = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert refused.status_code == 401
    assert refused.json()["detail"] == "access revoked"


def test_suspended_workspace_account_is_refused(monkeypatch) -> None:
    monkeypatch.setattr("app.workspace_directory.account_block_reason", lambda _practice, email: "suspended" if email == "alice@example.com" else "")
    refused = client.get("/auth/me", headers=_alice())
    assert refused.status_code == 401
    assert "suspended" in refused.json()["detail"]


def _session_cookie(response, name: str) -> str:
    for header in response.headers.get_list("set-cookie"):
        prefix = name + "="
        if header.startswith(prefix):
            return header.split(";", 1)[0][len(prefix):]
    return ""


def test_saved_idle_minutes_reload_and_do_not_end_the_session() -> None:
    from app.auth import COOKIE_NAME, token_payload

    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    started = int(time.time())
    token = issue_token(user, la=started - 6 * 60)
    client.cookies.set(COOKIE_NAME, token)
    saved = client.put("/compliance/settings", json={"idle_minutes": 5})
    assert saved.status_code == 200, saved.text
    assert saved.json()["idle_minutes"] == 5
    refreshed = _session_cookie(saved, COOKIE_NAME)
    assert refreshed
    assert int(token_payload(refreshed)["la"]) >= started
    client.cookies.set(COOKIE_NAME, refreshed)
    again = client.get("/compliance/settings")
    assert again.status_code == 200, again.text
    assert again.json()["idle_minutes"] == 5
    me = client.get("/auth/me")
    assert me.status_code == 200, me.text
    client.cookies.clear()


def test_stay_signed_in_refreshes_activity_through_six_minutes() -> None:
    from app.auth import COOKIE_NAME, token_payload
    from app.session_policy import rejection

    client.cookies.clear()
    saved = client.put("/compliance/settings", headers=_alice(), json={"idle_minutes": 5})
    assert saved.status_code == 200, saved.text
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    started = int(time.time())
    original_la = started - 4 * 60
    token = issue_token(user, iat=original_la, la=original_la)
    client.cookies.set(COOKIE_NAME, token)
    stayed = client.post("/auth/activity")
    assert stayed.status_code == 200, stayed.text
    refreshed = _session_cookie(stayed, COOKIE_NAME)
    assert refreshed
    payload = token_payload(refreshed)
    assert int(payload["la"]) >= started
    six_minutes = original_la + 6 * 60
    assert rejection(payload, "practice-a", now=six_minutes) == ""
    assert rejection({"iat": original_la, "la": original_la}, "practice-a", now=six_minutes) == "idle"
    client.cookies.set(COOKIE_NAME, refreshed)
    me = client.get("/auth/me")
    assert me.status_code == 200, me.text
    reset = client.put("/compliance/settings", headers=_alice(), json={"idle_minutes": 15})
    assert reset.status_code == 200, reset.text
    client.cookies.clear()


def test_settings_name_the_coo_and_keep_idle_in_range() -> None:
    seen = client.get("/compliance/settings", headers=_alice())
    assert seen.status_code == 200, seen.text
    body = seen.json()
    assert "operations@heart4change.org" in body["officials"]
    assert "Privacy Official" in body["officials"]
    assert "do not send email" in body["officials"]
    assert "Admin console" in body["two_step"] or "2-Step" in body["two_step"]
    assert "audit log" in body["break_glass"]
    bad = client.put("/compliance/settings", headers=_alice(), json={"idle_minutes": 1})
    assert bad.status_code == 400
    saved = client.put("/compliance/settings", headers=_alice(), json={"idle_minutes": 15})
    assert saved.status_code == 200, saved.text
    assert saved.json()["idle_minutes"] == 15
    page = open("app/static/index.html", encoding="utf-8").read()
    assert "clynotion.activity" in page
    assert "about a minute" in page
    assert 'role="alertdialog"' in page
    assert 'aria-live="assertive"' in page
    assert "Stay signed in" in page
    assert "position: fixed" in page
    topbar = page.split('id="topbar-user"', 1)[1].split("</div>", 1)[0]
    assert "idle-warning" not in topbar
    assert page.index("</main>") < page.index('id="idle-warning"')
    show = page.split("function showIdleWarning", 1)[1].split("function hideIdleWarning", 1)[0]
    assert "markActivity" not in show
    refresh = page.split("function refreshServerActivity", 1)[1].split("function armIdle", 1)[0]
    assert "/auth/activity" in refresh
    assert refresh.index("/auth/activity") < refresh.index("markActivity()")
    stay = page.split("function staySignedIn", 1)[1].split("function setSignedInChrome", 1)[0]
    assert "refreshServerActivity(true)" in stay
    listeners = page.split('["click", "keydown", "mousemove", "touchstart"]', 1)[1].split("window.addEventListener", 1)[0]
    assert "noteActivity()" in listeners
    assert "markActivity" not in listeners
    api_fn = page.split("async function api", 1)[1].split("function authErrorMessage", 1)[0]
    assert "res.status === 401" in api_fn
    assert "handleUnauthorized" in api_fn
    assert 'show("auth-panel")' in page
    assert "Signed out after " in page
    assert "minutes of inactivity." in page
    script = open("app/static/compliance.js", encoding="utf-8").read()
    assert "Sign out after " in script
    assert "minutes of inactivity" in script
    assert "settingsPaint" in script
    button = open("app/static/denials.js", encoding="utf-8").read()
    assert 'window.location.hash = "#settings";\n      return;' in button
    assert "restoreResult.textContent" in script
