"""Payer eligibility matrix. Synthetic people and payers only."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.credentialing.store import credentialing_store
from app.main import app
from app.platform.due import due_engine

client = TestClient(app)


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def test_prelicensed_is_not_billable_to_medicare_and_fields_stay_blank() -> None:
    subject = credentialing_store.save_subject(
        "practice-a",
        {
            "name": "Testperson Matrix",
            "kind": "clinician",
            "active": True,
            "license_type": "LSW",
            "promise_specialty": None,
            "group_assignment": None,
        },
        actor="qa",
    )
    licensed = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Licensed", "kind": "clinician", "active": True, "license_type": "LCSW"},
        actor="qa",
    )
    payer = credentialing_store.save_payer(
        "practice-a",
        {"name": "Sample Payer A", "type": "medicare", "billing_program": "medicare"},
        actor="qa",
    )
    other = credentialing_store.save_payer(
        "practice-a",
        {"name": "Sample Payer B", "type": "commercial"},
        actor="qa",
    )
    credentialing_store.save_enrollment(
        "practice-a",
        {
            "subject_id": licensed["id"],
            "payer_id": other["id"],
            "status": "in_network",
            "effective_on": "2026-01-01",
            "has_expiration": False,
            "note": "",
        },
        actor="qa",
    )
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice())
    assert viewed.status_code == 200, viewed.text
    body = viewed.json()
    assert "not a claim" in body["note"]
    blocked = next(item for item in body["cells"] if item["subject_id"] == subject["id"] and item["payer_id"] == payer["id"])
    assert blocked["status"] == "not_billable"
    assert "None is on file" in blocked["reason"]
    assert blocked["promise_specialty"] == ""
    assert blocked["group_assignment"] == ""
    assert blocked["service_location"] == ""
    assert blocked["license_type"] == "LSW"
    clear = next(item for item in body["cells"] if item["subject_id"] == licensed["id"] and item["payer_id"] == other["id"])
    assert clear["status"] == "enrolled"
    assert clear["effective_on"] == "2026-01-01"
    unknown = next(item for item in body["cells"] if item["subject_id"] == subject["id"] and item["payer_id"] == other["id"])
    assert unknown["status"] == "not_recorded"
    assert "not applied" in unknown["reason"]


def test_reportable_change_stays_open_until_proof_and_can_be_removed() -> None:
    subject = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Matrix", "kind": "clinician", "active": True, "license_type": "LCSW"},
        actor="qa",
    )
    other = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Other", "kind": "clinician", "active": True, "license_type": "LPC"},
        actor="qa",
    )
    credentialing_store.save_payer(
        "practice-a",
        {"name": "Sample Payer B", "type": "commercial"},
        actor="qa",
    )
    created = client.post(
        "/billing/reportable-changes",
        headers=_alice(),
        json={"subject_id": subject["id"], "kind": "address", "noted_on": "2026-10-31"},
    )
    assert created.status_code == 200, created.text
    change_id = created.json()["id"]
    assert created.json()["days"] == 30
    assert created.json()["due_on"] == "2026-11-30"
    ownership = client.post(
        "/billing/reportable-changes",
        headers=_alice(),
        json={"subject_id": subject["id"], "kind": "ownership", "noted_on": "2026-10-31"},
    )
    assert ownership.json()["days"] == 90
    open_items = [item for item in due_engine.list_open("practice-a") if item.source == "reportable-change"]
    assert any(item.source_ref == change_id for item in open_items)
    blocked = client.post(f"/due/{open_items[0].obligation_id}/complete", headers=_alice())
    assert blocked.status_code == 409
    proved = client.post(
        f"/billing/reportable-changes/{change_id}/proof",
        headers=_alice(),
        files={"upload": ("proof.pdf", b"synthetic-proof", "application/pdf")},
    )
    assert proved.status_code == 200, proved.text
    assert proved.json()["proof_sha256"]
    assert all(item.source_ref != change_id for item in due_engine.list_open("practice-a"))
    removed = client.delete(f"/billing/reportable-changes/{ownership.json()['id']}", headers=_alice())
    assert removed.status_code == 200, removed.text
    left = credentialing_store.reportable_changes("practice-a")
    assert [item["id"] for item in left] == [change_id]
    archived = client.post(f"/credentialing/subjects/{subject['id']}/archive", headers=_alice())
    assert archived.status_code == 200, archived.text
    again = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    assert all(item["subject_id"] != subject["id"] for item in again["cells"])
    assert any(item["subject_id"] == other["id"] for item in again["cells"])
