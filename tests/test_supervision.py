"""Supervisor of record. Synthetic people only."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.auth import User, issue_token
from app.compliance.store import compliance_store
from app.crypto import encrypt_utf8, generate_key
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


EASTERN = ZoneInfo("America/New_York")


def _today() -> date:
    return datetime.now(EASTERN).date()


def _bands(payload: dict) -> list:
    bands = payload.get("bands") or payload
    return list(bands.get("overdue") or []) + list(bands.get("this_week") or [])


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
    gap = next(item for item in _bands(home.json()) if item.get("source_ref") == "gap:" + pre["id"])
    assert "Testperson Matrix" in gap["title"]
    due = datetime.fromisoformat(gap["due_at"])
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    assert due.astimezone(EASTERN).date() == _today()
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


def test_ending_the_saved_approval_stops_coverage_without_a_second_row() -> None:
    pre = _person("Testperson Matrix", "LSW")
    lcsw = _person("Sample Supervisor", "LCSW")
    physician = _person("Sample Supervisor", "MD")
    ma = _payer("Sample Payer B", "medicaid_mco")
    medicare = _payer("Sample Payer A", "medicare")
    on = _today().isoformat()
    yesterday = (_today() - timedelta(days=1)).isoformat()
    ma_rel = _relate(pre, lcsw, "billing")
    ma_ok = _approve(ma_rel["id"], "ma", "approved")
    med_rel = _relate(pre, physician, "billing")
    med_ok = _approve(med_rel["id"], "medicare", "approved")
    assert ma_ok.status_code == 200 and med_ok.status_code == 200
    open_view = client.get("/billing/eligibility?on=" + on, headers=_alice()).json()
    assert _cell(open_view, pre, ma)["reason"] == ""
    assert _cell(open_view, pre, medicare)["reason"] == ""
    ended = client.put(
        "/credentialing/supervision/approvals/" + ma_ok.json()["id"],
        headers=_alice(),
        json={
            "relationship_id": ma_rel["id"],
            "program": "ma",
            "status": "approved",
            "effective_on": "2026-01-01",
            "ended_on": yesterday,
        },
    )
    assert ended.status_code == 200, ended.text
    withdrawn = client.put(
        "/credentialing/supervision/approvals/" + med_ok.json()["id"],
        headers=_alice(),
        json={
            "relationship_id": med_rel["id"],
            "program": "medicare",
            "status": "not_approved",
            "effective_on": "2026-01-01",
            "ended_on": "",
        },
    )
    assert withdrawn.status_code == 200, withdrawn.text
    viewed = client.get("/billing/eligibility?on=" + on, headers=_alice()).json()
    assert _cell(viewed, pre, ma)["status"] == "not_billable"
    assert _cell(viewed, pre, ma)["reason"] == WHY
    assert _cell(viewed, pre, medicare)["status"] == "not_billable"
    assert _cell(viewed, pre, medicare)["reason"] == WHY
    listed = client.get("/credentialing/supervision", headers=_alice()).json()
    ma_rows = [item for item in listed["approvals"] if item["id"] == ma_ok.json()["id"]]
    med_rows = [item for item in listed["approvals"] if item["id"] == med_ok.json()["id"]]
    assert len(ma_rows) == 1 and ma_rows[0]["ended_on"] == yesterday
    assert len(med_rows) == 1 and med_rows[0]["status"] == "not_approved"
    logged = [
        item
        for item in compliance_store.audit_entries("practice-a")
        if item.get("object_type") == "payer_approval" and item.get("object_id") == med_ok.json()["id"] and item.get("action") == "update"
    ]
    assert logged
    assert logged[-1]["diff"]["status"]["new"] == "not_approved"
    closed = client.put(
        "/credentialing/supervision/relationships/" + ma_rel["id"],
        headers=_alice(),
        json={
            "subject_id": pre["id"],
            "supervisor_kind": "staff",
            "supervisor_subject_id": lcsw["id"],
            "relationship_type": "billing",
            "started_on": "2026-01-01",
            "ended_on": yesterday,
        },
    )
    assert closed.status_code == 200, closed.text
    again = client.get("/credentialing/supervision", headers=_alice()).json()
    kept = next(item for item in again["relationships"] if item["id"] == ma_rel["id"])
    assert kept["ended_on"] == yesterday
    script = open("app/static/supervision.js", encoding="utf-8").read()
    assert "Add approval" in script
    assert "Add a supervisor" in script
    assert "Saved approval:" in script
    assert 'method: saved ? "PUT" : "POST"' in script
    catch = script.split("catch (error)", 1)[1].split("async function renderSupervision", 1)[0]
    assert "renderSupervision" not in catch


def test_archived_clinician_drops_off_home_and_a_real_gap_stays_open() -> None:
    active = _person("Testperson Other", "LSW")
    gone = _person("Testperson Matrix", "LSW")
    physician = _person("Sample Supervisor", "MD")
    relationship = _relate(gone, physician, "billing")
    soon = (_today() + timedelta(days=2)).isoformat()
    approval = _approve(relationship["id"], "medicare", "approved", effective="2026-01-01", ended=soon)
    assert approval.status_code == 200, approval.text
    before = client.get("/home", headers=_alice()).json()
    assert "approval:" + approval.json()["id"] in {item.get("source_ref") for item in _bands(before)}
    archived = client.post(f"/credentialing/subjects/{gone['id']}/archive", headers=_alice())
    assert archived.status_code == 200, archived.text
    after = client.get("/home", headers=_alice()).json()
    refs = {item.get("source_ref") for item in _bands(after)}
    assert "approval:" + approval.json()["id"] not in refs
    assert "gap:" + gone["id"] not in refs
    assert "gap:" + active["id"] in refs
    still = next(item for item in due_engine.list_open("practice-a") if item.source_ref == "gap:" + active["id"])
    assert still.status == "open"
    assert all(item.source_ref != "approval:" + approval.json()["id"] for item in due_engine.list_open("practice-a"))


def test_archived_clinician_is_hidden_on_the_supervision_tab_and_kept_in_the_file() -> None:
    active = _person("Testperson Other", "LSW")
    gone = _person("Testperson Matrix", "LSW")
    supervisor = _person("Sample Supervisor", "LCSW")
    payer = _payer("Sample Payer B", "medicaid_mco")
    relationship = _relate(gone, supervisor, "billing")
    approval = _approve(relationship["id"], "ma", "approved")
    assert approval.status_code == 200, approval.text
    archived_person = client.post(f"/credentialing/subjects/{gone['id']}/archive", headers=_alice())
    archived_supervisor = client.post(f"/credentialing/subjects/{supervisor['id']}/archive", headers=_alice())
    assert archived_person.status_code == 200, archived_person.text
    assert archived_supervisor.status_code == 200, archived_supervisor.text
    page = client.get("/credentialing/supervision", headers=_alice()).json()
    assert all(item["subject_id"] != gone["id"] for item in page["relationships"])
    assert all(item["id"] != approval.json()["id"] for item in page["approvals"])
    assert all(item["subject_id"] != gone["id"] for item in page["gaps"])
    assert all(item["id"] != gone["id"] for item in page["supervisees"])
    assert all(item["id"] not in {gone["id"], supervisor["id"]} for item in page["supervisors"])
    assert any(item["subject_id"] == active["id"] for item in page["gaps"])
    _, row = credentialing_store._load_practice("practice-a")
    stored = [item for item in row["supervisor_relationships"] if item.get("id") == relationship["id"]]
    stored_approval = [item for item in row["payer_approvals"] if item.get("id") == approval.json()["id"]]
    assert stored and stored_approval
    viewed = client.get("/billing/eligibility?on=" + _today().isoformat(), headers=_alice()).json()
    assert all(item["subject_id"] != gone["id"] for item in viewed["cells"])


def test_home_open_goes_to_credentialing_supervision_with_the_clinician_selected() -> None:
    page = open("app/static/index.html", encoding="utf-8").read()
    handler = page.split("async function openObligation", 1)[1].split("async function openSupervision", 1)[0]
    assert handler.index("supervisor-record") < handler.index('ob.source === "supervision"')
    assert "/#credentialing?section=supervision" in handler
    assert 'ref.indexOf("gap:") === 0' in handler
    assert "openSession(ob.source_ref)" in handler
    assert 'ob.source !== "supervisor-record"' in page
    script = open("app/static/supervision.js", encoding="utf-8").read()
    prefill = script.split("const known =", 1)[1].split("const listTitle", 1)[0]
    assert "clinician.value = prefillId" in prefill
    assert "Save supervisor" not in prefill
    assert "/credentialing/supervision/relationships" not in prefill
    opener = open("app/static/credentialing.js", encoding="utf-8").read()
    assert 'showSection("supervision", params.get("add")' in opener


def test_one_staff_and_one_outside_can_cover_the_same_dates() -> None:
    pre = _person("Testperson Matrix", "LSW")
    staff = _person("Sample Supervisor", "LCSW")
    payer = _payer("Sample Payer B", "medicaid_mco")
    on = _today().isoformat()
    internal = _relate(pre, staff, "licensure")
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
    second_staff = _relate(pre, staff, "billing")
    assert second_staff["id"] != internal["id"]
    listed = client.get("/credentialing/supervision", headers=_alice()).json()
    mine = [item for item in listed["relationships"] if item["subject_id"] == pre["id"]]
    assert {item["supervisor_kind"] for item in mine} >= {"staff", "outside"}
    assert all(item.get("source_ref") != "gap:" + pre["id"] for item in _bands(client.get("/home", headers=_alice()).json()))
    looked = client.get(
        "/credentialing/supervision/on?subject_id=" + pre["id"] + "&on=" + on,
        headers=_alice(),
    ).json()
    assert len(looked["relationships"]) >= 2
    assert {item["kind_label"] for item in looked["relationships"]} >= {"On staff", "Outside"}
    viewed = client.get("/billing/eligibility?on=" + on, headers=_alice()).json()
    cell = _cell(viewed, pre, payer)
    assert cell["status"] == "not_billable"
    assert cell["reason"] == WHY
    assert any("on staff" in line for line in cell["supervised_by"])
    assert any("outside" in line for line in cell["supervised_by"])
    approved = _approve(second_staff["id"], "ma", "approved")
    assert approved.status_code == 200, approved.text
    opened = client.get("/billing/eligibility?on=" + on, headers=_alice()).json()
    clear = _cell(opened, pre, payer)
    assert clear["reason"] == ""
    assert len(clear["supervised_by"]) >= 2


def test_existing_supervision_file_is_unchanged_when_it_is_only_read(monkeypatch, tmp_path) -> None:
    key = generate_key()
    monkeypatch.setenv("ATTUNE_DATA_ENCRYPTION_KEY", key)
    monkeypatch.setenv("ATTUNE_CREDENTIALING_PERSISTENCE", "file")
    path = tmp_path / "credentialing.enc"
    monkeypatch.setenv("ATTUNE_CREDENTIALING_DATA_PATH", str(path))
    payload = {
        "version": 1,
        "practices": {
            "practice-a": {
                "subjects": {
                    "testperson-matrix": {
                        "id": "testperson-matrix",
                        "name": "Testperson Matrix",
                        "kind": "clinician",
                        "active": True,
                        "archived": False,
                        "license_type": "LSW",
                    }
                },
                "payers": {},
                "enrollments": {},
                "reveal_audit": [],
                "reportable_changes": [],
                "supervised_arrangements": [],
                "supervisor_relationships": [
                    {
                        "id": "rel-stored",
                        "subject_id": "testperson-matrix",
                        "supervisor_kind": "staff",
                        "supervisor_subject_id": "sample-supervisor",
                        "outside_name": "",
                        "outside_license_type": "",
                        "outside_paid": "",
                        "relationship_type": "licensure",
                        "started_on": "2026-01-01",
                        "ended_on": "",
                        "note": "",
                    }
                ],
                "payer_approvals": [
                    {
                        "id": "appr-stored",
                        "relationship_id": "rel-stored",
                        "program": "ma",
                        "status": "not_approved",
                        "effective_on": "",
                        "ended_on": "",
                        "attestation_note": "",
                    }
                ],
            }
        },
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    path.write_bytes(encrypt_utf8(encoded))
    before = path.read_bytes()
    credentialing_store._file_cache.clear()
    try:
        from app.credentialing.reminders import sync_stored_practices

        sync_stored_practices()
        seen = client.get("/credentialing/supervision", headers=_alice())
        assert seen.status_code == 200, seen.text
        body = seen.json()
        assert any(item["id"] == "rel-stored" for item in body["relationships"])
        assert any(item["id"] == "appr-stored" for item in body["approvals"])
        matrix = client.get("/billing/eligibility?on=2026-12-02", headers=_alice())
        assert matrix.status_code == 200, matrix.text
        assert path.read_bytes() == before
    finally:
        credentialing_store._file_cache.clear()
