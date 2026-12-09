"""Lobby check-in. Fake clients only. Names are never stored."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.clinicians import clinician_store
from app.lobby.normalize import normalize_dob, normalize_name
from app.lobby.service import THANKS, advance
from app.lobby.service import EASTERN
from app.lobby.store import client_hmac, lobby_store
from app.main import app

client = TestClient(app)

CSV = (
    "Client ID,First Name,Last Name,Date of Birth,Assigned Clinician,MA,Payer\n"
    "TEST-0001,Test,Client,01/01/1990,Dana Okonkwo,yes,Medicare Advantage\n"
    "TEST-0002,Tést,Client,1990-01-01,Casey Quinn,no,Medicare Advantage\n"
)


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def _dana() -> dict[str, str]:
    dana = clinician_store.get("practice-a", "clin-a-dana")
    assert dana is not None
    dana.email = "dana@example.com"
    user = User("user-dana", "Dana Okonkwo", "practice-a", "dana@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def _jordan() -> dict[str, str]:
    user = User("user-jordan", "Jordan Lee", "practice-a", "jordan@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def _upload() -> dict:
    response = client.post(
        "/lobby/roster",
        headers=_alice(),
        files={"file": ("clients.csv", CSV.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _pair() -> None:
    code = client.post("/lobby/devices/code", headers=_alice(), json={"name": "Lobby iPad"}).json()["code"]
    paired = client.post("/kiosk/pair", json={"code": code})
    assert paired.status_code == 200


def _dump() -> str:
    return json.dumps(lobby_store._memory).lower()


def test_normalize_strips_accents_and_punctuation() -> None:
    assert normalize_name("  Tést-Client  ") == "test client"
    assert normalize_dob("01/01/1990") == "1990-01-01"
    key = b"k" * 32
    assert client_hmac(key, "Test", "Client", "01/01/1990") == client_hmac(key, "Tést", "Client", "1990-01-01")


def test_upload_stores_a_hash_and_counts_only() -> None:
    body = _upload()
    assert body["imported"] == 2
    assert body["unmatched_clinicians"] == 1
    text = json.dumps(body).lower()
    assert "test client" not in text
    assert "1990" not in text
    stored = _dump()
    assert "test client" not in stored
    assert "1990-01-01" not in stored
    assert "01/01/1990" not in stored
    assert "test-0001" in stored
    rows = {item["client_id"]: item for item in lobby_store.clients("practice-a")}
    assert rows["TEST-0001"]["ma"] is True
    assert rows["TEST-0002"]["ma"] is False
    assert rows["TEST-0001"]["clinician_id"] == "clin-a-dana"
    assert rows["TEST-0002"]["clinician_label"] == "casey quinn"
    mapped = client.post(
        "/lobby/roster/map",
        headers=_alice(),
        json={"labels": {"casey quinn": "clin-a-jordan"}},
    )
    assert mapped.status_code == 200
    assert lobby_store.clients("practice-a")[1]["clinician_id"] == "clin-a-jordan"
    toggled = client.post("/lobby/clients/TEST-0002/ma", headers=_alice(), json={"ma": True})
    assert toggled.status_code == 200
    assert lobby_store.clients("practice-a")[1]["ma"] is True
    forbidden = client.post(
        "/lobby/roster",
        headers=_jordan(),
        files={"file": ("clients.csv", CSV.encode("utf-8"), "text/csv")},
    )
    assert forbidden.status_code == 403


def test_kiosk_says_the_same_thing_and_hides_suggestions() -> None:
    _upload()
    page = client.get("/kiosk")
    assert page.status_code == 200
    html = page.text.lower()
    assert "datalist" not in html
    assert 'autocomplete="off"' in html
    assert "60000" in html
    _pair()
    hit = client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    miss = client.post("/kiosk/check-in", json={"first": "Nobody", "last": "Here", "dob": "02/02/1991"})
    assert hit.status_code == 200
    assert hit.json()["message"] == THANKS
    assert miss.json()["message"] == hit.json()["message"]
    stored = _dump()
    assert "nobody" not in stored
    assert "test client" not in stored
    sessions = lobby_store.sessions("practice-a")
    assert sessions[0]["client_id"] == "TEST-0001"
    assert sessions[0]["ma"] is True
    assert sessions[1]["unmatched"] is True
    assert sessions[1]["client_id"] == ""
    for _ in range(5):
        client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    limited = client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    assert limited.json()["message"] == THANKS
    assert len(lobby_store.sessions("practice-a")) == 6


def test_check_in_misses_then_starts_ends_and_exports() -> None:
    _upload()
    _pair()
    from app.lobby.service import check_in

    moment = datetime.now(EASTERN) - timedelta(minutes=6)
    device = lobby_store.devices("practice-a")[0]
    check_in("practice-a", device, "Test", "Client", "01/01/1990", now=moment)
    advance("practice-a")
    session = lobby_store.sessions("practice-a")[-1]
    assert session["alerts"][0]["status"] == "missed"
    assert session["alerts"][1]["status"] == "open"
    alerts = client.get("/lobby/poll", headers=_dana()).json()["alerts"]
    assert len(alerts) == 1
    assert alerts[0]["text"] == "Your client TEST-0001 has checked in"
    blocked = client.post(f"/lobby/sessions/{alerts[0]['id']}/start", headers=_jordan())
    assert blocked.status_code == 403
    started = client.post(f"/lobby/sessions/{alerts[0]['id']}/start", headers=_dana())
    assert started.status_code == 200
    again = client.post(f"/lobby/sessions/{alerts[0]['id']}/start", headers=_dana())
    assert again.status_code == 409
    ended = client.post(f"/lobby/sessions/{alerts[0]['id']}/end", headers=_dana())
    assert ended.status_code == 200
    assert ended.json()["status"] == "ended"
    assert client.post(f"/lobby/sessions/{alerts[0]['id']}/end", headers=_dana()).status_code == 409
    original = lobby_store.sessions("practice-a")[-1]["started_at"]
    day = datetime.now(EASTERN).date()
    fixed = client.post(
        f"/lobby/sessions/{alerts[0]['id']}/correct",
        headers=_alice(),
        json={"field": "start", "value": f"{day.isoformat()}T09:05:00-05:00", "reason": "clock was off"},
    )
    assert fixed.status_code == 200
    saved = lobby_store.sessions("practice-a")[-1]
    assert saved["started_at"] == original
    assert saved["effective_start"] != original
    assert saved["corrections"][0]["reason"] == "clock was off"
    exported = client.get("/lobby/audit.csv?client_id=TEST-0001&ma=1", headers=_alice())
    assert exported.status_code == 200
    assert "TEST-0001" in exported.text
    assert "Test Client" not in exported.text
    assert "1990" not in exported.text
    today = datetime.now(EASTERN).date()
    other = client.get(f"/lobby/audit.csv?date={(today + timedelta(days=1)).isoformat()}", headers=_alice())
    assert "TEST-0001" not in other.text
    audit = client.get(
        f"/lobby/audit?client_id=TEST-0001&start={(today - timedelta(days=1)).isoformat()}&end={today.isoformat()}&integrity=1",
        headers=_alice(),
    )
    assert audit.status_code == 200
    assert audit.json()["sessions"][0]["client_id"] == "TEST-0001"
    assert audit.json()["sessions"][0]["ma"] is True
    assert audit.json()["integrity"]["ok"] is True
    assert "Test Client" not in audit.text


def test_overnight_session_needs_review_and_is_not_closed() -> None:
    _upload()
    _pair()
    device = lobby_store.devices("practice-a")[0]
    from app.lobby.service import check_in

    check_in("practice-a", device, "Test", "Client", "01/01/1990")
    session_id = lobby_store.sessions("practice-a")[-1]["id"]
    client.post(f"/lobby/sessions/{session_id}/start", headers=_dana())
    advance("practice-a", now=datetime.now(EASTERN) + timedelta(days=1))
    saved = lobby_store.sessions("practice-a")[-1]
    assert saved["status"] == "needs_review"
    assert saved["ended_at"] == ""


def test_reupload_keeps_session_history() -> None:
    _upload()
    _pair()
    client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    session_id = lobby_store.sessions("practice-a")[-1]["id"]
    _upload()
    assert lobby_store.sessions("practice-a")[-1]["id"] == session_id
    assert len(lobby_store.clients("practice-a")) == 2


def test_alert_poll_does_not_refresh_the_session() -> None:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    token = issue_token(user, la=int(time.time()) - 120)
    cookies = {"attune_token": token}
    headers = {"Authorization": f"Bearer {token}"}
    poll = client.get("/lobby/poll", headers=headers, cookies=cookies)
    assert poll.status_code == 200
    assert "attune_token" not in "".join(poll.headers.get_list("set-cookie"))
    me = client.get("/auth/me", headers=headers, cookies=cookies)
    assert me.status_code == 200
    assert "attune_token" in "".join(me.headers.get_list("set-cookie"))


def test_start_later_stops_the_alerts() -> None:
    _upload()
    _pair()
    hit = client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    assert hit.json()["message"] == THANKS
    alerts = client.get("/lobby/poll", headers=_dana()).json()["alerts"]
    assert alerts[0]["text"] == "Your client TEST-0001 has checked in"
    later = client.post(f"/lobby/sessions/{alerts[0]['id']}/later", headers=_dana())
    assert later.status_code == 200
    assert later.json()["status"] == "checked_in"
    assert client.get("/lobby/poll", headers=_dana()).json()["alerts"] == []
    mine = client.get("/lobby/sessions?scope=mine", headers=_dana()).json()["sessions"]
    assert mine[0]["status"] == "checked_in"
    assert mine[0]["client_id"] == "TEST-0001"


def test_lobby_pages_are_wired() -> None:
    page = client.get("/")
    assert 'id="settings-lobby"' in page.text
    assert 'id="lobby-alert"' in page.text
    assert "/static/lobby.js?v=0.30.39" in page.text
    script = client.get("/static/lobby.js")
    assert "Lobby check-in" in script.text
    assert "Save correction" in script.text
    assert "Corrected (was " in script.text
    assert "function staffLabel" in script.text
    assert "missed_count" in script.text
    assert "badge" in script.text
    assert "Helped at front desk" in script.text
    assert "showAlerts" in script.text
    assert "The original time is still on the record." in script.text
    assert 'timeRoute.path === "lobby"' in page.text
    assert 'timeRoute.path === "settings-lobby"' in page.text
    kiosk = client.get("/kiosk")
    assert "/kiosk/heartbeat" in kiosk.text
    assert "30000" in kiosk.text


def test_alerts_stack_and_front_desk_is_acknowledge_only() -> None:
    _upload()
    dana = clinician_store.get("practice-a", "clin-a-dana")
    assert dana is not None
    dana.email = "alice@example.com"
    _pair()
    client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    client.post("/kiosk/check-in", json={"first": "Nobody", "last": "Here", "dob": "02/02/1991"})
    alerts = client.get("/lobby/poll", headers=_alice()).json()["alerts"]
    assert len(alerts) == 2
    front = next(item for item in alerts if item["kind"] == "front_desk")
    session = next(item for item in alerts if item["kind"] == "session")
    assert session["text"] == "Your client TEST-0001 has checked in"
    assert "Start session" not in front["text"]
    refused = client.post(f"/lobby/sessions/{front['id']}/start", headers=_alice())
    assert refused.status_code == 409
    acked = client.post(f"/lobby/sessions/{front['id']}/ack", headers=_alice())
    assert acked.status_code == 200
    body = acked.json()
    assert body["status"] == "acknowledged"
    assert body["started_at"] == ""
    assert body["ended_at"] == ""
    assert body["acknowledged_by"] == "alice@example.com"
    assert body["acknowledged_at"]
    remaining = client.get("/lobby/poll", headers=_alice()).json()["alerts"]
    assert [item["id"] for item in remaining] == [session["id"]]


def test_missed_alert_records_the_miss_time_and_a_new_send() -> None:
    from app.lobby.service import advance, check_in, eastern_clock

    _upload()
    _pair()
    moment = datetime.now(EASTERN) - timedelta(minutes=6)
    device = lobby_store.devices("practice-a")[0]
    check_in("practice-a", device, "Test", "Client", "01/01/1990", now=moment)
    advance("practice-a")
    saved = lobby_store.sessions("practice-a")[-1]
    missed = saved["alerts"][0]
    resent = saved["alerts"][1]
    assert missed["status"] == "missed"
    sent = datetime.fromisoformat(missed["sent_at"])
    marked = datetime.fromisoformat(missed["missed_at"])
    assert abs((marked - sent).total_seconds() - 300) < 2
    assert resent["status"] == "open"
    alerts = client.get("/lobby/poll", headers=_dana()).json()["alerts"]
    assert alerts[0]["missed_count"] == 1
    assert alerts[0]["badge"].startswith("Missed 1 time, sent again at ")
    assert alerts[0]["alert_id"] == resent["id"]
    exported = client.get("/lobby/audit.csv", headers=_alice())
    text = exported.text
    assert f"sent {eastern_clock(missed['sent_at'])}" in text
    assert f"missed {eastern_clock(missed['missed_at'])}" in text
    assert f"sent {eastern_clock(resent['sent_at'])}" in text
    from app.compliance.store import compliance_store

    actions = [item.get("action") for item in compliance_store.audit_entries("practice-a")]
    assert actions.count("lobby_alert_sent") >= 2
    assert "lobby_alert_missed" in actions


def test_ended_session_csv_shows_original_and_corrected_times() -> None:
    _upload()
    _pair()
    client.post("/kiosk/check-in", json={"first": "Test", "last": "Client", "dob": "01/01/1990"})
    alerts = client.get("/lobby/poll", headers=_dana()).json()["alerts"]
    session_id = alerts[0]["id"]
    client.post(f"/lobby/sessions/{session_id}/start", headers=_dana())
    ended = client.post(f"/lobby/sessions/{session_id}/end", headers=_dana())
    assert ended.status_code == 200
    body = ended.json()
    assert body["original_start_display"]
    assert body["original_end_display"]
    assert body["duration_seconds"] >= 0
    assert body["clinician_name"] == "Dana Okonkwo"
    original_end = body["original_end_display"]
    fixed = client.post(
        f"/lobby/sessions/{session_id}/correct",
        headers=_alice(),
        json={"field": "end", "value": (datetime.now(EASTERN) + timedelta(hours=1)).isoformat(), "reason": "clock was off"},
    )
    assert fixed.status_code == 200
    assert fixed.json()["original_end_display"] == original_end
    assert fixed.json()["ended_display"] != original_end
    assert fixed.json()["corrected"] is True
    exported = client.get(f"/lobby/audit.csv?client_id=TEST-0001", headers=_alice())
    text = exported.text
    assert "original_end" in text.splitlines()[0]
    assert "corrected_end" in text.splitlines()[0]
    assert "correction_reason" in text.splitlines()[0]
    assert "corrected_by" in text.splitlines()[0]
    assert "corrected_at" in text.splitlines()[0]
    assert "clinician_name" in text.splitlines()[0]
    assert "Dana Okonkwo" in text
    assert original_end in text
    assert "clock was off" in text
    assert "clinician_id" in text.splitlines()[0]
    audit = client.get("/lobby/audit?client_id=TEST-0001", headers=_alice())
    shown = audit.json()["sessions"][0]
    assert "clinician_id" not in shown
    assert shown["clinician_name"] == "Dana Okonkwo"
    assert shown["ended_display"] != shown["original_end_display"]
    assert "alice@example.com" in text
    assert "Test Client" not in text


def test_revoked_kiosk_heartbeat_asks_to_pair_again() -> None:
    _upload()
    _pair()
    beating = client.get("/kiosk/heartbeat")
    assert beating.status_code == 200
    assert beating.json()["paired"] is True
    device_id = lobby_store.devices("practice-a")[0]["id"]
    revoked = client.post(f"/lobby/devices/{device_id}/revoke", headers=_alice())
    assert revoked.status_code == 200
    again = client.get("/kiosk/heartbeat")
    assert again.status_code == 401
    assert "paired" in again.json()["detail"].lower()
