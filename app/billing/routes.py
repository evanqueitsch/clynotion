"""Billing home and the QuickBooks permission check. No claims and no money movement."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.access.permissions import CREDENTIALING_MANAGE, CREDENTIALING_SENSITIVE, HR_RECORDS_MANAGE, QUICKBOOKS_MONEY
from app.access.resolve import has_permission, is_owner
from app.auth import CurrentUser
from app.comply.registry import ensure_seeded_clocks
from app.credentialing.digest import digest_enabled, send_weekly_digest
from app.credentialing.reminders import sync_reminders
from app.credentialing.store import credentialing_store
from app.employees.store import employees_store
from app.platform.due import due_engine

router = APIRouter(tags=["billing"])

BILLING_CODES = {"o4": "Encounter form reconciliation against notes", "o12": "Claims aging review — 365-day filing bar"}


class DigestBody(BaseModel):
    enabled: bool


class ReturnBody(BaseModel):
    note: str = ""


class ReportableBody(BaseModel):
    subject_id: str
    kind: str
    noted_on: str


def _reader(user: CurrentUser) -> None:
    if is_owner(user) or has_permission(user, "tool:billing") or has_permission(user, CREDENTIALING_MANAGE) or has_permission(user, "capability:manage_roles"):
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


def _admin(user: CurrentUser) -> None:
    if not (is_owner(user) or has_permission(user, "capability:manage_roles")):
        raise HTTPException(status_code=403, detail="Only an Admin can change that.")


def _money(user: CurrentUser) -> None:
    if not has_permission(user, QUICKBOOKS_MONEY):
        raise HTTPException(status_code=403, detail="You do not have access to that.")


def _billing_obligations(practice_id: str) -> list[dict[str, Any]]:
    rows = []
    for ob in due_engine.list_open(practice_id):
        if ob.source == "compliance_registry" and ob.source_ref in BILLING_CODES:
            rows.append(
                {
                    "obligation_id": ob.obligation_id,
                    "code": ob.source_ref,
                    "title": ob.title,
                    "due_at": ob.due_at,
                    "status": ob.status,
                    "href": "/#comply",
                }
            )
    rows.sort(key=lambda item: item["code"])
    return rows


def _action_items(practice_id: str) -> list[dict[str, str]]:
    bands = due_engine.bands(practice_id)
    items = []
    seen: set[str] = set()
    for ob in bands["overdue"] + bands["this_week"]:
        if ob.domain != "credentialing" and ob.source != "hiring-payroll":
            continue
        seen.add(ob.obligation_id)
        items.append(
            {
                "title": ob.title,
                "due_at": ob.due_at,
                "href": ob.href,
                "band": "overdue" if ob in bands["overdue"] else "this_week",
            }
        )
    for ob in due_engine.list_open(practice_id):
        if ob.source != "hiring-payroll" or ob.obligation_id in seen:
            continue
        items.append(
            {
                "title": ob.title,
                "due_at": ob.due_at,
                "href": ob.href,
                "band": "upcoming",
            }
        )
    return items


@router.get("/billing/eligibility")
def billing_eligibility(user: CurrentUser, on: str = "") -> dict[str, Any]:
    """Clinician by payer for one date. Reads credentialing. Does not write it."""
    _reader(user)
    try:
        day = date.fromisoformat(on[:10]) if on else date.today()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Use a YYYY-MM-DD date.") from exc
    from app.credentialing.matrix import matrix_for

    return matrix_for(user.practice_id, day)


@router.get("/billing/reportable-changes")
def list_reportable_changes(user: CurrentUser) -> dict[str, Any]:
    """Open reportable changes and the clinicians who can be selected. No enrollment edits."""
    _reader(user)
    _, row = credentialing_store._load_practice(user.practice_id)
    names = {
        str(item.get("id") or ""): str(item.get("name") or "")
        for item in (row.get("subjects") or {}).values()
        if isinstance(item, dict) and item.get("kind") == "clinician" and not item.get("archived")
    }
    changes = []
    for item in credentialing_store.reportable_changes(user.practice_id):
        if str(item.get("proof_sha256") or "").strip():
            continue
        changes.append(
            {
                "id": item.get("id") or "",
                "subject_id": item.get("subject_id") or "",
                "clinician": names.get(str(item.get("subject_id") or ""), ""),
                "kind": item.get("kind") or "",
                "noted_on": item.get("noted_on") or "",
                "due_on": item.get("due_on") or "",
                "days": item.get("days") or 0,
            }
        )
    clinicians = [{"id": key, "name": value} for key, value in sorted(names.items(), key=lambda pair: pair[1].casefold())]
    return {"changes": changes, "clinicians": clinicians}


@router.post("/billing/reportable-changes")
def post_reportable_change(body: ReportableBody, user: CurrentUser) -> dict[str, Any]:
    """Open a 30- or 90-day task. Does not change enrollment status."""
    _reader(user)
    try:
        change = credentialing_store.add_reportable_change(
            user.practice_id,
            {"subject_id": body.subject_id, "kind": body.kind, "noted_on": body.noted_on},
            actor=(user.email or user.username or "").strip().lower(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Clinician not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    due = datetime.combine(date.fromisoformat(change["due_on"]), time(17, 0), tzinfo=ZoneInfo("America/New_York"))
    due_engine.upsert(
        practice_id=user.practice_id,
        domain="credentialing",
        source="reportable-change",
        title=f"Report {change['kind'].replace('_', ' ')} change",
        owner_user_id=user.user_id,
        due_at=due.isoformat(),
        href="/#billing",
        source_ref=str(change["id"]),
        status="open",
    )
    return change


@router.post("/billing/reportable-changes/{change_id}/proof")
async def post_reportable_proof(
    change_id: str,
    user: CurrentUser,
    upload: UploadFile = File(...),
) -> dict[str, Any]:
    """Attach proof, then close the task. Other changes stay open."""
    _reader(user)
    data = await upload.read()
    if not data or len(data) > 8_000_000:
        raise HTTPException(status_code=400, detail="Attach a file under 8 MB.")
    name = re.sub(r"[^A-Za-z0-9._-]", "", upload.filename or "")[:80] or "proof.pdf"
    try:
        stored = credentialing_store.attach_reportable_proof(
            user.practice_id,
            change_id,
            filename=name,
            digest=hashlib.sha256(data).hexdigest(),
            size=len(data),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Change not found.") from exc
    due_engine.complete(practice_id=user.practice_id, source="reportable-change", source_ref=change_id)
    return stored


@router.delete("/billing/reportable-changes/{change_id}")
def delete_reportable_change(change_id: str, user: CurrentUser) -> dict[str, Any]:
    """Remove one change created here. Enrollment rows are not deleted."""
    _reader(user)
    try:
        removed = credentialing_store.remove_reportable_change(user.practice_id, change_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Change not found.") from exc
    due_engine.upsert(
        practice_id=user.practice_id,
        domain="credentialing",
        source="reportable-change",
        title="Reportable change removed",
        owner_user_id=user.user_id,
        due_at=datetime.now(ZoneInfo("America/New_York")).isoformat(),
        href="/#billing",
        source_ref=change_id,
        status="cancelled",
    )
    return {"id": removed["id"], "removed": True}


@router.get("/billing")
def billing_home(user: CurrentUser) -> dict[str, Any]:
    ensure_seeded_clocks(practice_id=user.practice_id, owner_user_id=user.user_id)
    counts = sync_reminders(user.practice_id, user.user_id)
    return {
        "digest_enabled": digest_enabled(user.practice_id),
        "can_toggle_digest": is_owner(user) or has_permission(user, "capability:manage_roles"),
        "reminder_counts": counts,
        "action_items": _action_items(user.practice_id),
        "obligations": _billing_obligations(user.practice_id),
        "links": [
            {"name": "Credentialing grid", "href": "/#credentialing"},
            {"name": "Coverage check (not the payer matrix)", "href": "/#eligibility"},
        ],
        "employee_changes": employees_store.recent_changes(user.practice_id),
        "employee_pending": employees_store.pending_queue(user.practice_id, reveal=False),
    }


@router.post("/billing/obligations/{obligation_id}/complete")
def complete_billing_obligation(obligation_id: str, user: CurrentUser) -> dict[str, Any]:
    ob = due_engine.get(obligation_id)
    if ob is None or ob.practice_id != user.practice_id or ob.source_ref not in BILLING_CODES:
        raise HTTPException(status_code=404, detail="obligation not found")
    done = due_engine.complete_by_id(obligation_id, practice_id=user.practice_id)
    if done is None:
        raise HTTPException(status_code=404, detail="obligation not found")
    return {"obligation_id": done.obligation_id, "code": done.source_ref, "status": done.status}


@router.put("/billing/digest")
def put_digest(body: DigestBody, user: CurrentUser) -> dict[str, bool]:
    _admin(user)
    credentialing_store.set_digest_enabled(user.practice_id, body.enabled)
    return {"enabled": digest_enabled(user.practice_id)}


@router.post("/billing/digest/preview")
def preview_digest(user: CurrentUser) -> dict[str, str | bool]:
    """Preview only. Does not send."""
    _admin(user)
    result = send_weekly_digest(user.practice_id)
    return result


def _can_decide(user: CurrentUser) -> None:
    if is_owner(user) or has_permission(user, CREDENTIALING_MANAGE) or has_permission(user, HR_RECORDS_MANAGE):
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


@router.post("/billing/employee-changes/{change_id}/review")
def review_employee_change(change_id: str, user: CurrentUser) -> dict[str, bool]:
    try:
        employees_store.mark_reviewed(user.practice_id, change_id, (user.email or "").strip().lower())
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Change not found.") from exc
    return {"ok": True}


@router.post("/billing/employee-pending/{pending_id}/approve")
def approve_employee_pending(pending_id: str, user: CurrentUser) -> dict[str, bool]:
    _can_decide(user)
    try:
        employees_store.approve(user.practice_id, pending_id, (user.email or "").strip().lower())
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Change not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/billing/employee-pending/{pending_id}/return")
def return_employee_pending(pending_id: str, body: ReturnBody, user: CurrentUser) -> dict[str, bool]:
    _can_decide(user)
    try:
        employees_store.return_pending(
            user.practice_id, pending_id, (user.email or "").strip().lower(), body.note
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Change not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/billing/employee-pending/{pending_id}/reveal")
def reveal_employee_pending(pending_id: str, user: CurrentUser) -> dict[str, str]:
    if not (is_owner(user) or has_permission(user, CREDENTIALING_SENSITIVE)):
        raise HTTPException(status_code=403, detail="You do not have access to that.")
    try:
        return employees_store.reveal_pending(
            user.practice_id, pending_id, (user.email or "").strip().lower()
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Change not found.") from exc


@router.get("/quickbooks")
def quickbooks_money(user: CurrentUser) -> dict[str, bool]:
    _money(user)
    return {"ok": True}
