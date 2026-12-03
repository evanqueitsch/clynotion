"""HTTP routes for exclusion screening and the audit log.

Screening changes and match resolution are Admin only. Billing can read a
hire's exclusion status. The audit log is Admin, plus Practice Owner read-only.
There is no route that edits or deletes an audit entry or a screening result.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from app.access.resolve import assigned_role_id, has_permission, is_owner
from app.auth import CurrentUser
from app.compliance.audit_chain import note, public_entry, show_et, verify_chain
from app.compliance.masking import scrub_text
from app.compliance.pdftext import text_pdf
from app.compliance.schedule import run_scheduled
from app.compliance.screening import (
    ScreeningError,
    filtered_screenings,
    gate,
    public_screening,
    record_manual_medicheck,
    close_orphaned_test_matches,
    record_test_match,
    resolve_match,
    resolve_person,
    roster,
    roster_counts,
    run_screening,
    sam_status,
)
from app.compliance.store import compliance_store

router = APIRouter(tags=["compliance"])


class SettingsBody(BaseModel):
    monthly_screening_enabled: Optional[bool] = None
    integrity_check_enabled: Optional[bool] = None
    drive_folder_id: Optional[str] = None
    idle_minutes: Optional[int] = None


class ScreenBody(BaseModel):
    person_id: str = ""
    confirm: str = ""


class FixtureBody(BaseModel):
    person_id: str
    list_name: str = "leie"
    csv_text: str = ""


class ResolveBody(BaseModel):
    decision: str
    note: str = ""


class PersonResolveBody(BaseModel):
    review_id: str
    decision: str
    note: str = ""


class SamRetryBody(BaseModel):
    review_id: str = ""


class SupervisorBody(BaseModel):
    name: str = ""
    active: Optional[bool] = None
    id: str = ""


def _admin(user: CurrentUser) -> None:
    if is_owner(user) or assigned_role_id(user) == "admin":
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


def _audit_reader(user: CurrentUser) -> None:
    role = assigned_role_id(user)
    if is_owner(user) or role in {"admin", "practice_owner"}:
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


def _hire_reader(user: CurrentUser) -> None:
    if is_owner(user) or assigned_role_id(user) == "admin":
        return
    if has_permission(user, "tool:billing") or has_permission(user, "capability:hiring_payroll") or has_permission(user, "tool:hiring_onboarding"):
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


def _actor(user: CurrentUser) -> str:
    return (user.email or user.username or "").strip()


def _call(fn):
    try:
        return fn()
    except ScreeningError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


def _settings_public(practice_id: str) -> dict[str, Any]:
    settings = compliance_store.settings(practice_id)
    folder = str(settings.get("drive_folder_id") or "").strip()
    monthly_on = bool(settings.get("monthly_screening_enabled"))
    integrity_on = bool(settings.get("integrity_check_enabled"))
    if monthly_on:
        monthly_detail = (
            "On. Screening runs on the first business day of the month at 7:00 AM Eastern. No email is sent."
        )
    else:
        monthly_detail = (
            "Off. Screening runs on the first business day of the month at 7:00 AM Eastern, "
            "and only after this is turned on. No email is sent."
        )
    if integrity_on:
        integrity_detail = (
            "On. The daily check runs after 7:00 AM Eastern. Verify log still runs when you press the button."
        )
    else:
        integrity_detail = (
            "Off. The daily check runs only after this is turned on. Verify log still runs when you press the button."
        )
    from app.session_policy import idle_minutes
    from app.workspace_directory import two_step_report

    if folder:
        drive_detail = "A daily copy is sent to the saved Shared Drive folder. Clear the folder id to turn the copy off."
    else:
        drive_detail = "No folder is set, so the daily copy does not run. Paste a Shared Drive folder id to turn it on."
    return {
        "monthly_screening_enabled": monthly_on,
        "integrity_check_enabled": integrity_on,
        "drive_folder_id": folder,
        "drive_status": "Configured" if folder else "Not configured",
        "sam_status": sam_status(),
        "monthly_detail": monthly_detail,
        "integrity_detail": integrity_detail,
        "drive_detail": drive_detail,
        "idle_minutes": idle_minutes(practice_id),
        "officials": (
            "Compliance Officer, Privacy Official, and Security Official: "
            "Evan (operations@heart4change.org). Compliance alerts stay in the app for that mailbox. "
            "Scheduled jobs do not send email."
        ),
        "two_step": two_step_report(practice_id),
        "break_glass": (
            "Break-glass access is the owner mailbox operations@heart4change.org. "
            "Role changes are written to the audit log. "
            "A timed emergency grant for someone else is not built yet."
        ),
        "backup_status": _backup_line(practice_id),
    }


def _eastern_clock(iso: str) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("America/New_York"))
    moment = moment.astimezone(ZoneInfo("America/New_York"))
    hour = moment.hour % 12 or 12
    ampm = "AM" if moment.hour < 12 else "PM"
    return f"{moment.strftime('%b')} {moment.day}, {moment.year}, {hour}:{moment.minute:02d} {ampm} ET"


def _backup_line(practice_id: str) -> str:
    from app.backups import backup_status, bucket_name

    item = backup_status(practice_id)
    if not bucket_name():
        return (
            "Off-server backup: Not configured. Encrypted files stay on the server until a "
            "US backup bucket is connected. No key file is used. Scheduled jobs do not send email."
        )
    if item.get("backup_at"):
        label = "OK" if item["backup"] == "ok" else str(item["backup"])
        reason = f" ({item['backup_detail']})" if item.get("backup_detail") else ""
        backup_line = f"Last backup: {label}{reason} at {_eastern_clock(item['backup_at'])}."
    else:
        backup_line = "Last backup: no copy has run yet."
    if item.get("restore_at"):
        reason = f" ({item['restore_detail']})" if item.get("restore_detail") else ""
        restore_line = (
            f"Last restore test: {item['restore_test']}{reason} at {_eastern_clock(item['restore_at'])}."
        )
    else:
        restore_line = "Last restore test: not run yet."
    return (
        "Off-server backup: Configured.\n"
        f"{backup_line}\n"
        f"{restore_line}\n"
        "No key file is used. Scheduled jobs do not send email."
    )


@router.post("/compliance/backup")
def post_backup(user: CurrentUser) -> dict[str, Any]:
    """Admin only. Copies encrypted files to a new object name. Does not send mail."""
    _admin(user)
    from app.backups import run_backup

    result = run_backup(user.practice_id)
    if result["status"] == "not_configured":
        raise HTTPException(
            status_code=400,
            detail="Backup storage is not set up yet. Nothing was copied and no email was sent.",
        )
    if result["status"] != "ok":
        reason = str(result.get("detail") or "Backup copy did not finish.")
        raise HTTPException(
            status_code=502,
            detail=f"{reason} Nothing on this server was changed and no email was sent.",
        )
    return result


@router.post("/compliance/restore-test")
def post_restore_test(user: CurrentUser) -> dict[str, Any]:
    """Admin only. Restores into a temporary folder, not the live data directory."""
    _admin(user)
    from app.backups import run_restore_test

    result = run_restore_test(user.practice_id)
    if result["status"] == "not_configured":
        raise HTTPException(
            status_code=400,
            detail="Backup storage is not set up yet. Nothing was copied and no email was sent.",
        )
    if result["status"] != "passed":
        reason = str(result.get("detail") or "Restore test did not pass.")
        raise HTTPException(status_code=409, detail=f"{reason} No email was sent.")
    return result


@router.get("/compliance/settings")
def get_settings(user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    return _settings_public(user.practice_id)


def _folder_id(value: str) -> str:
    """A Shared Drive folder id, or blank to turn the copy off. The value is not echoed."""
    text = str(value or "").strip()
    if not text:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,120}", text):
        raise HTTPException(
            status_code=400,
            detail="Enter a Shared Drive folder id, or leave it blank to turn the copy off.",
        )
    return text


@router.put("/compliance/settings")
def put_settings(body: SettingsBody, user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    before = compliance_store.settings(user.practice_id)
    updates = body.model_dump(exclude_none=True)
    if "drive_folder_id" in updates:
        updates["drive_folder_id"] = _folder_id(str(updates.get("drive_folder_id") or ""))
    if "idle_minutes" in updates:
        from app.session_policy import clamp_idle_minutes

        try:
            updates["idle_minutes"] = clamp_idle_minutes(updates.get("idle_minutes"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = compliance_store.save_settings(user.practice_id, updates)
    note(
        user.practice_id,
        action="settings_change",
        object_type="compliance_settings",
        object_id=user.practice_id,
        actor=_actor(user),
        before={key: before.get(key) for key in ("monthly_screening_enabled", "integrity_check_enabled", "drive_folder_id")},
        after={key: updated.get(key) for key in ("monthly_screening_enabled", "integrity_check_enabled", "drive_folder_id")},
    )
    return _settings_public(user.practice_id)


@router.get("/compliance/roster")
def get_roster(user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    from app.compliance.screening import test_people

    people = []
    for item in roster(user.practice_id):
        people.append({"person_id": item["person_id"], "name": item["name"], "kind": item["kind"], "test_record": False})
    tests = []
    for item in test_people(user.practice_id):
        tests.append(
            {
                "person_id": item["person_id"],
                "name": item["name"],
                "kind": "test",
                "test_record": True,
                "created_on": item.get("created_on") or "",
            }
        )
    return {
        "people": people,
        "test_people": tests,
        "counts": roster_counts(people),
        "sam_status": sam_status(),
    }


@router.post("/compliance/test-hires")
def post_test_hire(user: CurrentUser) -> dict[str, Any]:
    """Create one flagged test hire. No email, no Drive folder, no personnel record."""
    _admin(user)
    from app.hiring.engine import HiringError, hiring

    try:
        return hiring.create_test_hire(user.practice_id, _actor(user))
    except HiringError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


@router.post("/compliance/screening/run")
def post_run(body: ScreenBody, user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    person_ids = [body.person_id] if body.person_id else None
    return _call(
        lambda: run_screening(
            user.practice_id,
            _actor(user),
            person_ids=person_ids,
            purpose="manual",
            confirm=body.confirm,
        )
    )


@router.post("/compliance/screening/fixture")
def post_fixture(body: FixtureBody, user: CurrentUser) -> dict[str, Any]:
    """Record a synthetic TEST possible match. The pasted text is ignored."""
    _admin(user)
    _ = body.csv_text
    _ = body.list_name
    return _call(lambda: record_test_match(user.practice_id, _actor(user), person_id=body.person_id))


@router.get("/compliance/screening")
def list_screenings(
    user: CurrentUser,
    person_id: str = "",
    month: str = "",
    list_name: str = "",
    include_test: bool = False,
) -> dict[str, Any]:
    _admin(user)
    close_orphaned_test_matches(user.practice_id, actor=_actor(user))
    rows = filtered_screenings(
        user.practice_id,
        person_id=person_id,
        month=month,
        list_name=list_name,
        include_test=include_test,
    )
    resolutions = compliance_store.resolutions(user.practice_id)
    return {"results": rows, "resolutions": resolutions}


@router.get("/compliance/screening/hire/{hire_id}")
def hire_status(hire_id: str, user: CurrentUser) -> dict[str, Any]:
    _hire_reader(user)
    return gate(user.practice_id, f"hire:{hire_id}")


@router.post("/compliance/screening/hire/{hire_id}")
def screen_hire(hire_id: str, user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    return _call(
        lambda: run_screening(
            user.practice_id,
            _actor(user),
            person_ids=[f"hire:{hire_id}"],
            purpose="pre_hire",
        )
    )


@router.post("/compliance/reviews/sam-retry")
def post_sam_retry(body: SamRetryBody, user: CurrentUser) -> dict[str, Any]:
    """Retry a SAM detail read. Does not change a screening result or a decision."""
    _admin(user)
    from app.compliance.review import refresh_sam_details, review_packets

    refresh_sam_details(user.practice_id, review_id=body.review_id)
    return {
        "people": review_packets(user.practice_id),
        "test_people": review_packets(user.practice_id, test_only=True),
    }


@router.post("/compliance/reviews/decide")
def post_person_review(body: PersonResolveBody, user: CurrentUser) -> dict[str, Any]:
    """One decision for every open list on that person."""
    _admin(user)
    return _call(
        lambda: resolve_person(
            user.practice_id,
            body.review_id,
            decision=body.decision,
            note_text=body.note,
            actor=_actor(user),
        )
    )


@router.post("/compliance/reviews/{result_id}")
def post_review(result_id: str, body: ResolveBody, user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    return _call(
        lambda: resolve_match(
            user.practice_id,
            result_id,
            decision=body.decision,
            note_text=body.note,
            actor=_actor(user),
        )
    )


@router.get("/compliance/reviews/open")
def get_open_reviews(user: CurrentUser) -> dict[str, Any]:
    """Grouped possible-match reviews. Backfill adds list detail and does not change a result."""
    _admin(user)
    from app.compliance.review import review_packets, sync_review_obligations

    sync_review_obligations(user.practice_id)
    try:
        people = review_packets(user.practice_id)
        test_people = review_packets(user.practice_id, test_only=True)
    except Exception:
        from app.compliance.sources import logger

        logger.warning("reviews_open reason=packet_failed")
        people = []
        test_people = []
    return {"people": people, "test_people": test_people}


@router.post("/compliance/medicheck/manual")
async def post_manual(
    user: CurrentUser,
    person_id: str = Form(...),
    checked_on: str = Form(...),
    comment: str = Form(""),
    upload: UploadFile = File(...),
) -> dict[str, Any]:
    _admin(user)
    data = await upload.read()
    return _call(
        lambda: record_manual_medicheck(
            user.practice_id,
            person_id=person_id,
            checked_on=checked_on,
            filename=upload.filename or "medicheck.pdf",
            data=data,
            actor=_actor(user),
            comment=comment,
        )
    )


@router.post("/compliance/supervisors")
def post_supervisor(body: SupervisorBody, user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    try:
        if body.id:
            stored = compliance_store.save_outside_supervisor(
                user.practice_id, {"id": body.id, "active": bool(body.active)}
            )
        else:
            stored = compliance_store.save_outside_supervisor(
                user.practice_id, {"name": body.name, "paid": True, "active": True}
            )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That supervisor was not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    note(
        user.practice_id,
        action="update" if body.id else "create",
        object_type="outside_supervisor",
        object_id=str(stored.get("id") or ""),
        actor=_actor(user),
        diff={"active": stored.get("active"), "paid": stored.get("paid")},
    )
    return {"id": stored.get("id"), "name": stored.get("name"), "active": stored.get("active")}


def _screening_lines(rows: list[dict[str, Any]]) -> list[str]:
    lines = ["Exclusion screening evidence"]
    for item in rows:
        lines.append(
            " | ".join(
                [
                    item.get("checked_at_et") or "",
                    item.get("display_name") or "",
                    item.get("list_name") or "",
                    item.get("result") or "",
                    item.get("list_updated_on") or "",
                    item.get("source_sha256") or "",
                ]
            )
        )
    return lines


def _log_export(user: CurrentUser, kind: str, object_type: str, count: int) -> None:
    note(
        user.practice_id,
        action="export",
        object_type=object_type,
        object_id=kind,
        actor=_actor(user),
        diff={"format": kind, "rows": count},
    )


@router.get("/compliance/screening/export.csv")
def export_screening_csv(
    user: CurrentUser,
    person_id: str = "",
    month: str = "",
    list_name: str = "",
) -> Response:
    _admin(user)
    rows = filtered_screenings(user.practice_id, person_id=person_id, month=month, list_name=list_name)
    _log_export(user, "csv", "exclusion_screening", len(rows))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["checked_at_et", "person_id", "display_name", "list", "result", "list_updated_on", "source_sha256", "detail"])
    for item in rows:
        writer.writerow(
            [
                item["checked_at_et"],
                item["person_id"],
                item["display_name"],
                item["list_name"],
                item["result"],
                item["list_updated_on"],
                item["source_sha256"],
                scrub_text(item["detail"]),
            ]
        )
    return Response(content=buffer.getvalue(), media_type="text/csv")


@router.get("/compliance/screening/export.pdf")
def export_screening_pdf(
    user: CurrentUser,
    person_id: str = "",
    month: str = "",
    list_name: str = "",
) -> Response:
    _admin(user)
    rows = filtered_screenings(user.practice_id, person_id=person_id, month=month, list_name=list_name)
    _log_export(user, "pdf", "exclusion_screening", len(rows))
    return Response(content=text_pdf(_screening_lines(rows), title="Exclusion screening"), media_type="application/pdf")


def _filtered_audit(
    practice_id: str,
    *,
    person: str = "",
    action: str = "",
    object_type: str = "",
    start: str = "",
    end: str = "",
) -> list[dict[str, Any]]:
    rows = [public_entry(item) for item in compliance_store.audit_entries(practice_id)]
    if person:
        needle = person.casefold()
        rows = [
            item
            for item in rows
            if needle in str(item["actor"]).casefold() or needle in str(item["object_id"]).casefold()
        ]
    if action:
        rows = [item for item in rows if item["action"] == action]
    if object_type:
        rows = [item for item in rows if item["object_type"] == object_type]
    if start:
        rows = [item for item in rows if str(item["ts"])[:10] >= start]
    if end:
        rows = [item for item in rows if str(item["ts"])[:10] <= end]
    return rows


@router.get("/compliance/audit")
def list_audit(
    user: CurrentUser,
    person: str = "",
    action: str = "",
    object_type: str = "",
    start: str = "",
    end: str = "",
) -> dict[str, Any]:
    _audit_reader(user)
    rows = _filtered_audit(user.practice_id, person=person, action=action, object_type=object_type, start=start, end=end)
    checks = compliance_store.integrity(user.practice_id)
    latest = checks[-1] if checks else None
    return {
        "entries": rows,
        "integrity": (
            {
                "at": latest.get("at") or "",
                "at_et": show_et(str(latest.get("at") or "")),
                "ok": bool(latest.get("ok")),
                "checked": latest.get("checked") or 0,
                "head_hash": latest.get("head_hash") or "",
            }
            if latest
            else None
        ),
        "read_only": assigned_role_id(user) == "practice_owner" and not is_owner(user),
    }


@router.post("/compliance/audit/verify")
def post_verify(user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    return verify_chain(user.practice_id, actor=_actor(user), actor_role=assigned_role_id(user))


@router.api_route("/compliance/audit/{entry_id}", methods=["PUT", "PATCH", "DELETE"])
def reject_audit_edit(entry_id: str, user: CurrentUser) -> None:
    _admin(user)
    raise HTTPException(status_code=405, detail="Audit entries cannot be changed or deleted.")


@router.api_route("/compliance/screening/{result_id}", methods=["PUT", "PATCH", "DELETE"])
def reject_screening_edit(result_id: str, user: CurrentUser) -> None:
    _admin(user)
    raise HTTPException(status_code=405, detail="Screening results cannot be changed or deleted.")


@router.get("/compliance/audit/export.csv")
def export_audit_csv(
    user: CurrentUser,
    person: str = "",
    action: str = "",
    object_type: str = "",
    start: str = "",
    end: str = "",
) -> Response:
    _audit_reader(user)
    prior = _filtered_audit(user.practice_id, person=person, action=action, object_type=object_type, start=start, end=end)
    _log_export(user, "csv", "audit_chain", len(prior) + 1)
    rows = _filtered_audit(user.practice_id, person=person, action=action, object_type=object_type, start=start, end=end)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["ts_et", "actor", "actor_role", "action", "object_type", "object_id", "ip", "hash"])
    for item in rows:
        writer.writerow(
            [
                item["ts_et"],
                item["actor"],
                item["actor_role"],
                item["action"],
                item["object_type"],
                item["object_id"],
                item["ip"],
                item["hash"],
            ]
        )
    return Response(content=buffer.getvalue(), media_type="text/csv")


@router.get("/compliance/audit/export.pdf")
def export_audit_pdf(
    user: CurrentUser,
    person: str = "",
    action: str = "",
    object_type: str = "",
    start: str = "",
    end: str = "",
) -> Response:
    _audit_reader(user)
    prior = _filtered_audit(user.practice_id, person=person, action=action, object_type=object_type, start=start, end=end)
    _log_export(user, "pdf", "audit_chain", len(prior) + 1)
    rows = _filtered_audit(user.practice_id, person=person, action=action, object_type=object_type, start=start, end=end)
    lines = ["Audit log"]
    for item in rows:
        lines.append(
            " | ".join(
                [
                    item["ts_et"],
                    item["actor"],
                    item["actor_role"],
                    item["action"],
                    item["object_type"],
                    item["object_id"],
                ]
            )
        )
    return Response(content=text_pdf(lines, title="Audit log"), media_type="application/pdf")


@router.post("/internal/compliance/tick")
def compliance_tick(request: Request) -> dict[str, str]:
    """Same cron secret as weekly hours. Does nothing while the toggles are off."""
    from app.hr.time_routes import _require_cron

    _require_cron(request)
    return run_scheduled()
