"""Supervisor of record. Synthetic people only."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.compliance.store import compliance_store
from app.credentialing.store import credentialing_store
from app.main import app
from app.platform.due import due_engine

client = TestClient(app)
WHY = (
    "Not billable. Pre-licensed clinicians cannot bill Medicare or MA/PerformCare "
    "unless an approved supervised arrangement is on file. None is on file."
)
NOT_ELIGIBLE = "The credentialing record marks this as not eligible to bill this insurance."


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def _person(name: str, license_type: str) -> dict:
    return credentialing_store.save_subject(
        "practice-a",
        {"name": name, "kind": "clinician", "active": True, "license_type": license_type},
        actor="qa",
    )


def _payer(name: str, payer_type: str, program: str = "") -> dict:
    body = {"name": name, "type": payer_type}
    if program:
        body["billing_program"] = program
    return credentialing_store.save_payer("practice-a", body, actor="qa")


def _cell(body: dict, subject: dict, payer: dict) -> dict:
    return next(item for item in body["cells"] if item["subject_id"] == subject["id"] and item["payer_id"] == payer["id"])


def _relate(subject: dict, supervisor: dict, relationship_type: str, *, started: str = "2026-01-01", ended: str = "") -> dict:
    response = client.post(
        "/credentialing/supervision/relationships",
        headers=_alice(),
        json={
            "subject_id": subject["id"],
            "supervisor_kind": "staff",
            "supervisor_subject_id": supervisor["id"],
            "relationship_type": relationship_type,
            "started_on": started,
            "ended_on": ended,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _approve(relationship_id: str, program: str, status: str, *, effective: str = "2026-01-01", ended: str = "") -> object:
    return client.post(
        "/credentialing/supervision/approvals",
        headers=_alice(),
        json={
            "relationship_id": relationship_id,
            "program": program,
            "status": status,
            "effective_on": effective,
            "ended_on": ended,
        },
    )


def test_supervision_rules_and_matrix_stay_conservative() -> None:
    pre = _person("Testperson Matrix", "LSW")
    licensed = _person("Testperson Licensed", "LCSW")
    supervisor = _person("Sample Supervisor", "LCSW")
    physician = _person("Sample Supervisor", "MD")
    medicare = _payer("Sample Payer A", "medicare")
    ma = _payer("Sample Payer B", "medicaid_mco")
    commercial = _payer("Sample Payer C", "commercial")
    perform = _payer("Sample Payer D", "commercial", "performcare")

    licensure = _relate(pre, supervisor, "licensure")
    refused = _approve(licensure["id"], "ma", "approved")
    assert refused.status_code == 400
    assert refused.json()["detail"]["field"] == "relationship_type"

    billing = _relate(pre, supervisor, "billing")
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    blocked = _cell(viewed, pre, ma)
    assert blocked["status"] == "not_billable"
    assert blocked["reason"] == WHY
    assert blocked["billing_program"] == ""

    pending = _approve(billing["id"], "ma", "pending", effective="2026-01-01")
    assert pending.status_code == 200, pending.text
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    assert _cell(viewed, pre, ma)["reason"] == WHY

    approved = _approve(billing["id"], "ma", "approved", effective="2026-01-01")
    assert approved.status_code == 200, approved.text
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    opened = _cell(viewed, pre, ma)
    assert opened["status"] == "not_recorded"
    assert opened["reason"] == ""
    assert _cell(viewed, pre, medicare)["reason"] == WHY
    assert _cell(viewed, pre, perform)["status"] == "not_recorded"
    assert _cell(viewed, pre, commercial)["reason"] == ""

    outside = client.post(
        "/credentialing/supervision/relationships",
        headers=_alice(),
        json={
            "subject_id": pre["id"],
            "supervisor_kind": "outside",
            "outside_name": "Sample Supervisor",
            "outside_license_type": "LPC",
            "outside_paid": "no",
            "relationship_type": "billing",
            "started_on": "2026-01-01",
        },
    )
    assert outside.status_code == 200, outside.text
    before = compliance_store.outside_supervisors("practice-a")
    assert all(item.get("name") != "Sample Supervisor" for item in before)
    medicare_block = _approve(billing["id"], "medicare", "approved")
    assert medicare_block.status_code == 400
    detail = medicare_block.json()["detail"]
    assert detail["field"] == "approval_status"
    assert "Medicare cannot be marked Approved" in detail["message"]
    _, row = credentialing_store._load_practice("practice-a")
    row["payer_approvals"].append(
        {
            "id": "appr-bad",
            "relationship_id": billing["id"],
            "program": "medicare",
            "status": "approved",
            "effective_on": "2026-01-01",
            "ended_on": "",
        }
    )
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    assert _cell(viewed, pre, medicare)["reason"] == WHY

    physician_rel = _relate(pre, physician, "billing")
    saved = _approve(physician_rel["id"], "medicare", "approved")
    assert saved.status_code == 200, saved.text
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    assert _cell(viewed, pre, medicare)["reason"] == ""
    assert _cell(viewed, pre, ma)["reason"] == ""
    ended = client.put(
        "/credentialing/supervision/approvals/" + saved.json()["id"],
        headers=_alice(),
        json={
            "relationship_id": physician_rel["id"],
            "program": "medicare",
            "status": "approved",
            "effective_on": "2026-01-01",
            "ended_on": "2026-06-01",
        },
    )
    assert ended.status_code == 200, ended.text
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    assert _cell(viewed, pre, medicare)["reason"] == WHY

    credentialing_store.save_enrollment(
        "practice-a",
        {"subject_id": licensed["id"], "payer_id": commercial["id"], "status": "not_eligible", "has_expiration": False, "note": ""},
        actor="qa",
    )
    credentialing_store.save_enrollment(
        "practice-a",
        {"subject_id": pre["id"], "payer_id": ma["id"], "status": "not_eligible", "has_expiration": False, "note": ""},
        actor="qa",
    )
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    assert _cell(viewed, licensed, commercial)["status"] == "not_billable"
    assert _cell(viewed, licensed, commercial)["reason"] == NOT_ELIGIBLE
    assert _cell(viewed, pre, ma)["reason"] == NOT_ELIGIBLE

    grid = client.get("/credentialing/grid", headers=_alice()).json()
    stored = {item["id"]: item.get("billing_program") or "" for item in grid["payers"]}
    assert stored[medicare["id"]] == ""
    assert stored[ma["id"]] == ""
    logged = [
        item
        for item in compliance_store.audit_entries("practice-a")
        if item.get("object_type") == "supervisor_relationship" and item.get("object_id") == outside.json()["id"]
    ]
    assert logged
    assert "Sample Supervisor" not in str(logged[-1]["diff"])
    page = open("app/static/index.html", encoding="utf-8").read()
    assert 'ob.source !== "supervisor-record"' in page
    script = open("app/static/supervision.js", encoding="utf-8").read()
    assert "Saving…" in script
    assert "approval_status" in script
    assert "not confirmation" in script or "our record" in open("app/credentialing/supervision.py", encoding="utf-8").read()


def test_fifteen_prelicensed_rows_stay_blocked_without_approvals() -> None:
    people = [_person(name, "LSW") for name in ("Testperson Matrix", "Testperson Licensed", "Testperson Other")]
    payers = []
    for index, payer_type in enumerate(("medicare", "medicaid_mco", "medicare", "medicaid_mco", "medicare")):
        payers.append(_payer(f"Sample Payer {chr(65 + index)}", payer_type))
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    cells = [
        _cell(viewed, person, payer)
        for person in people
        for payer in payers
    ]
    assert len(cells) == 15
    assert {item["status"] for item in cells} == {"not_billable"}
    assert {item["reason"] for item in cells} == {WHY}
    assert {item["billing_program"] for item in cells} == {""}


def test_home_shows_gaps_and_does_not_close_without_a_record_change() -> None:
    pre = _person("Testperson Matrix", "LSW")
    supervisor = _person("Sample Supervisor", "LCSW")
    home = client.get("/home", headers=_alice())
    assert home.status_code == 200, home.text
    gap = next(item for item in home.json()["bands"]["overdue"] if item.get("source_ref") == "gap:" + pre["id"])
    assert "Testperson Matrix" in gap["title"]
    blocked = client.post(f"/due/{gap['obligation_id']}/complete", headers=_alice())
    assert blocked.status_code == 409
    assert any(item.source_ref == "gap:" + pre["id"] for item in due_engine.list_open("practice-a"))
    _relate(pre, supervisor, "licensure")
    again = client.get("/home", headers=_alice()).json()["bands"]
    assert all(item.get("source_ref") != "gap:" + pre["id"] for item in again["overdue"] + again["this_week"])

    billing = _relate(pre, supervisor, "billing")
    soon = (date.today() + timedelta(days=3)).isoformat()
    later = (date.today() + timedelta(days=30)).isoformat()
    near = _approve(billing["id"], "ma", "approved", effective="2026-01-01", ended=soon)
    far = _approve(billing["id"], "other", "approved", effective="2026-01-01", ended=later)
    assert near.status_code == 200, near.text
    assert far.status_code == 200, far.text
    listed = client.get("/credentialing/supervision", headers=_alice()).json()
    ids = {item["id"] for item in listed["approvals"]}
    assert near.json()["id"] in ids and far.json()["id"] in ids
    due = client.get("/home", headers=_alice()).json()["bands"]
    refs = {item.get("source_ref") for item in due["overdue"] + due["this_week"]}
    assert "approval:" + near.json()["id"] in refs
    assert "approval:" + far.json()["id"] not in refs
