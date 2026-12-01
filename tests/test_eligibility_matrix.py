"""Payer eligibility matrix. Synthetic people and payers only."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.compliance.store import compliance_store
from app.credentialing.store import credentialing_store
from app.main import app
from app.platform.due import due_engine

client = TestClient(app)


def _alice() -> dict[str, str]:
    user = User("user-alice", "alice", "practice-a", "alice@example.com")
    return {"Authorization": f"Bearer {issue_token(user)}"}


def test_unknown_license_is_not_treated_as_prelicensed() -> None:
    from app.credentialing.matrix import is_prelicensed

    assert is_prelicensed("") is None
    assert is_prelicensed("Coach") is False
    assert is_prelicensed("LSW") is True
    assert is_prelicensed("LCSW") is False
    subject = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Coach", "kind": "clinician", "active": True, "license_type": "Coach"},
        actor="qa",
    )
    payer = credentialing_store.save_payer(
        "practice-a",
        {"name": "Sample Payer A", "type": "medicare", "billing_program": "medicare"},
        actor="qa",
    )
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()
    cell = next(item for item in viewed["cells"] if item["subject_id"] == subject["id"] and item["payer_id"] == payer["id"])
    assert cell["status"] == "not_recorded"
    assert "Not billable" not in cell["reason"]


def test_billing_program_saves_without_touching_an_unset_payer() -> None:
    created = client.post(
        "/credentialing/payers",
        headers=_alice(),
        json={"name": "Sample Payer A", "type": "commercial"},
    )
    assert created.status_code == 200, created.text
    payer_id = created.json()["id"]
    assert created.json()["billing_program"] == ""
    untouched = client.post(
        "/credentialing/payers",
        headers=_alice(),
        json={"name": "Sample Payer B", "type": "commercial"},
    )
    saved = client.put(
        "/credentialing/payers/" + payer_id,
        headers=_alice(),
        json={"name": "Sample Payer A", "type": "commercial", "billing_program": "medicare"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["billing_program"] == "medicare"
    grid = client.get("/credentialing/grid", headers=_alice()).json()
    again = next(item for item in grid["payers"] if item["id"] == payer_id)
    other = next(item for item in grid["payers"] if item["id"] == untouched.json()["id"])
    assert again["billing_program"] == "medicare"
    assert other["billing_program"] == ""
    logged = [
        item
        for item in compliance_store.audit_entries("practice-a")
        if item["action"] == "update" and item["object_type"] == "payer_billing_program"
    ]
    assert logged[-1]["object_id"] == payer_id
    assert logged[-1]["diff"]["billing_program"]["new"] == "medicare"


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
    assert unknown["program"] == "Commercial"
    assert unknown["billing_program"] == ""
    assert "not applied" not in unknown["reason"]
    assert "Not billable" not in unknown["reason"]


def test_not_eligible_enrollment_explains_not_billable_unless_the_arrangement_rule_wins() -> None:
    licensed = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Licensed", "kind": "clinician", "active": True, "license_type": "LCSW"},
        actor="qa",
    )
    pre = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Matrix", "kind": "clinician", "active": True, "license_type": "LSW"},
        actor="qa",
    )
    commercial = credentialing_store.save_payer("practice-a", {"name": "Sample Payer C", "type": "commercial"}, actor="qa")
    ma = credentialing_store.save_payer("practice-a", {"name": "Sample Payer B", "type": "medicaid_mco"}, actor="qa")
    for subject, payer in ((licensed, commercial), (pre, ma)):
        credentialing_store.save_enrollment(
            "practice-a",
            {
                "subject_id": subject["id"],
                "payer_id": payer["id"],
                "status": "not_eligible",
                "has_expiration": False,
                "note": "",
            },
            actor="qa",
        )
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()

    def cell(subject: dict, payer: dict) -> dict:
        return next(item for item in viewed["cells"] if item["subject_id"] == subject["id"] and item["payer_id"] == payer["id"])

    commercial_cell = cell(licensed, commercial)
    assert commercial_cell["status"] == "not_billable"
    assert commercial_cell["reason"] == "The credentialing record marks this as not eligible to bill this insurance."
    assert commercial_cell["billing_program"] == ""
    ma_cell = cell(pre, ma)
    assert ma_cell["status"] == "not_billable"
    assert "None is on file" in ma_cell["reason"]
    assert "not eligible to bill" not in ma_cell["reason"]
    assert ma_cell["billing_program"] == ""
    script = open("app/static/billing.js", encoding="utf-8").read()
    assert "item.reason" in script
    assert "row.title" not in script


def test_blank_billing_program_uses_payer_type_and_does_not_write_it() -> None:
    pre = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Matrix", "kind": "clinician", "active": True, "license_type": "LSW"},
        actor="qa",
    )
    licensed = credentialing_store.save_subject(
        "practice-a",
        {"name": "Testperson Licensed", "kind": "clinician", "active": True, "license_type": "LCSW"},
        actor="qa",
    )
    medicare = credentialing_store.save_payer("practice-a", {"name": "Sample Payer A", "type": "medicare"}, actor="qa")
    ma = credentialing_store.save_payer("practice-a", {"name": "Sample Payer B", "type": "medicaid_mco"}, actor="qa")
    commercial = credentialing_store.save_payer("practice-a", {"name": "Sample Payer C", "type": "commercial"}, actor="qa")
    chip = credentialing_store.save_payer("practice-a", {"name": "Sample Payer D", "type": "chip"}, actor="qa")
    chosen = credentialing_store.save_payer(
        "practice-a",
        {"name": "Sample Payer E", "type": "medicare", "billing_program": "other"},
        actor="qa",
    )
    blank = {"id": "payer-blank", "name": "Sample Payer F", "type": "", "billing_program": ""}
    _, row = credentialing_store._load_practice("practice-a")
    row["payers"]["payer-blank"] = blank
    viewed = client.get("/billing/eligibility?on=2026-12-01", headers=_alice()).json()

    def cell(subject: dict, payer: dict) -> dict:
        return next(item for item in viewed["cells"] if item["subject_id"] == subject["id"] and item["payer_id"] == payer["id"])

    blocked = cell(pre, medicare)
    assert blocked["status"] == "not_billable"
    assert "None is on file" in blocked["reason"]
    assert blocked["program"] == "Medicare"
    assert blocked["billing_program"] == ""
    ma_cell = cell(pre, ma)
    assert ma_cell["status"] == "not_billable"
    assert "None is on file" in ma_cell["reason"]
    assert ma_cell["program"] == "Medicaid MCO"
    assert ma_cell["billing_program"] == ""
    for payer, label in ((commercial, "Commercial"), (chip, "CHIP")):
        open_cell = cell(pre, payer)
        assert open_cell["status"] == "not_recorded"
        assert open_cell["program"] == label
        assert open_cell["billing_program"] == ""
        assert "not applied" not in open_cell["reason"]
        assert "Not billable" not in open_cell["reason"]
    clear = cell(licensed, medicare)
    assert clear["status"] == "not_recorded"
    assert "Not billable" not in clear["reason"]
    assert clear["program"] == "Medicare"
    other = cell(pre, chosen)
    assert other["status"] == "not_recorded"
    assert other["program"] == "Other"
    assert other["billing_program"] == "other"
    assert "Not billable" not in other["reason"]
    unset = cell(pre, blank)
    assert unset["status"] == "not_recorded"
    assert unset["program"] == ""
    assert "not applied" in unset["reason"]
    again = client.get("/credentialing/grid", headers=_alice()).json()
    stored = {item["id"]: item["billing_program"] for item in again["payers"]}
    assert stored[medicare["id"]] == ""
    assert stored[ma["id"]] == ""
    assert stored[commercial["id"]] == ""
    assert stored[chip["id"]] == ""
    script = open("app/static/billing.js", encoding="utf-8").read()
    assert "item.program" in script
    assert "Medicaid MCO" not in script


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
    listed = client.get("/billing/reportable-changes", headers=_alice())
    assert listed.status_code == 200
    open_change = next(item for item in listed.json()["changes"] if item["id"] == change_id)
    assert open_change["due_on"] == "2026-11-30"
    assert open_change["clinician"] == "Testperson Matrix"
    blocked = client.post(f"/due/{open_items[0].obligation_id}/complete", headers=_alice())
    assert blocked.status_code == 409
    assert "Billing page" in blocked.text
    assert any(item.source_ref == change_id for item in due_engine.list_open("practice-a"))
    page = open("app/static/index.html", encoding="utf-8").read()
    assert 'ob.source !== "reportable-change"' in page
    script = open("app/static/billing.js", encoding="utf-8").read()
    assert "No enrollment on file" in script
    assert "Enrollment expired" in script
    assert "Not billable" in script
    assert "Log this change" in script
    payer_form = open("app/static/credentialing.js", encoding="utf-8").read()
    assert "Billing program" in payer_form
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
