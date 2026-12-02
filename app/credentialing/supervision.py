"""Dated supervisor relationships and payer-approval records.

Nothing here writes billing_program, enrollment status, or a payer type.
An approval counts only when a person saved Approved. License type never
creates one. This record is not confirmation that a payer approved billing.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.dates import DATE_HINT, calendar_date, parse_calendar_date

EASTERN = ZoneInfo("America/New_York")
SOURCE = "supervisor-record"
HOME_HREF = "/#credentialing?section=supervision"
_BEHAVIORAL = {
    "lcsw",
    "lpc",
    "lmft",
    "lsw",
    "lapc",
    "lamft",
    "psychologist",
    "psyd",
    "intern",
    "associate",
    "supervisee",
    "prelicensed",
}
_INDEPENDENT = {"lcsw", "lpc", "lmft", "psychologist", "psyd", "md", "do"}
_RELATIONSHIP_TYPES = {"licensure": "Licensure", "billing": "Billing", "both": "Both"}
_APPROVAL_STATUS = {
    "not_approved": "Not approved",
    "pending": "Pending",
    "approved": "Approved",
}
_PROGRAMS = {"medicare": "Medicare", "ma": "MA / PerformCare", "other": "Other"}
MEDICARE_REFUSAL = (
    "Medicare cannot be marked Approved for this supervisor. "
    "Medicare does not let an LCSW, LPC, LMFT, or other non-physician clinician "
    "bill for someone else's work. An MD or DO can be marked Approved only when you choose Approved yourself."
)


class SupervisionError(ValueError):
    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


def _tokens(license_type: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (license_type or "").casefold()))


def is_physician_license(license_type: str) -> bool:
    """MD or DO, and not a behavioral-health license. Blank is not a physician."""
    tokens = _tokens(license_type)
    if not tokens or tokens & _BEHAVIORAL:
        return False
    return bool(tokens & {"md", "do"})


def is_independent_license(license_type: str) -> bool:
    from app.credentialing.matrix import is_prelicensed

    if is_prelicensed(license_type) is not False:
        return False
    return bool(_tokens(license_type) & _INDEPENDENT)


def _covers(started: str, ended: str, on: date) -> bool:
    start = calendar_date(started)
    if start is None or start > on:
        return False
    end = calendar_date(ended) if str(ended or "").strip() else None
    if end is not None and end < on:
        return False
    return True


def _program_matches(rule: str, stored: str) -> bool:
    if rule == "medicare":
        return stored == "medicare"
    if rule in {"ma", "performcare"}:
        return stored in {"ma", "performcare"}
    return False


def supervisor_license(row: dict[str, Any], relationship: dict[str, Any]) -> str:
    if str(relationship.get("supervisor_kind") or "") == "staff":
        subject = (row.get("subjects") or {}).get(str(relationship.get("supervisor_subject_id") or ""))
        if isinstance(subject, dict):
            return str(subject.get("license_type") or "")
        return ""
    return str(relationship.get("outside_license_type") or "")


def relationships_covering(row: dict[str, Any], subject_id: str, on: date) -> list[dict[str, Any]]:
    """Every relationship whose dates include this day. Read only. Does not sort stored rows."""
    found = []
    for item in row.get("supervisor_relationships") or []:
        if not isinstance(item, dict) or str(item.get("subject_id") or "") != subject_id:
            continue
        if _covers(str(item.get("started_on") or ""), str(item.get("ended_on") or ""), on):
            found.append(public_relationship(row, item))
    return found


def billing_unblocked(row: dict[str, Any], subject_id: str, program: str, on: date) -> bool:
    """True only when a billing relationship and an explicit Approved record cover the date.

    Licensure-only supervision does not count. Medicare also requires an MD or DO
    supervisor. A stored Approved row for any other license does not unblock Medicare.
    """
    if program not in {"medicare", "ma", "performcare"}:
        return False
    relationships = {
        str(item.get("id") or ""): item
        for item in (row.get("supervisor_relationships") or [])
        if isinstance(item, dict)
    }
    for approval in row.get("payer_approvals") or []:
        if not isinstance(approval, dict):
            continue
        if str(approval.get("status") or "") != "approved":
            continue
        if not _program_matches(program, str(approval.get("program") or "")):
            continue
        if not _covers(str(approval.get("effective_on") or ""), str(approval.get("ended_on") or ""), on):
            continue
        relationship = relationships.get(str(approval.get("relationship_id") or ""))
        if relationship is None or str(relationship.get("subject_id") or "") != subject_id:
            continue
        if str(relationship.get("relationship_type") or "") not in {"billing", "both"}:
            continue
        if not _covers(str(relationship.get("started_on") or ""), str(relationship.get("ended_on") or ""), on):
            continue
        if program == "medicare" and not is_physician_license(supervisor_license(row, relationship)):
            continue
        return True
    return False


def _subject(row: dict[str, Any], subject_id: str) -> Optional[dict[str, Any]]:
    subject = (row.get("subjects") or {}).get(subject_id)
    if not isinstance(subject, dict) or subject.get("archived") or subject.get("kind") != "clinician":
        return None
    if subject.get("active", True) is False:
        return None
    return subject


def _dates(started_raw: str, ended_raw: str, *, start_field: str, end_field: str, start_label: str) -> tuple[str, str]:
    try:
        started = parse_calendar_date(started_raw)
    except ValueError as exc:
        raise SupervisionError(str(exc), start_field) from exc
    if not started:
        raise SupervisionError(f"Enter the {start_label}. " + DATE_HINT, start_field)
    try:
        ended = parse_calendar_date(ended_raw)
    except ValueError as exc:
        raise SupervisionError(str(exc), end_field) from exc
    if ended and calendar_date(ended) < calendar_date(started):
        raise SupervisionError("The end date cannot be before the start date.", end_field)
    return started, ended


def prepare_relationship(row: dict[str, Any], body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    subject_id = str(body.get("subject_id") or "").strip()
    if _subject(row, subject_id) is None:
        raise SupervisionError("Choose the clinician who is being supervised.", "supervisee")
    kind = str(body.get("supervisor_kind") or "").strip().lower()
    if kind not in {"staff", "outside"}:
        raise SupervisionError("Choose a supervisor on staff, or an outside supervisor.", "supervisor")
    supervisor_id = ""
    outside_name = ""
    outside_license = ""
    outside_paid = ""
    if kind == "staff":
        supervisor_id = str(body.get("supervisor_subject_id") or "").strip()
        supervisor = _subject(row, supervisor_id)
        if supervisor is None:
            raise SupervisionError("Choose the supervisor.", "supervisor")
        if supervisor_id == subject_id:
            raise SupervisionError("A clinician cannot be their own supervisor.", "supervisor")
        if not is_independent_license(str(supervisor.get("license_type") or "")):
            raise SupervisionError(
                "A supervisor on staff needs an independent license, such as LCSW, LPC, LMFT, or MD.",
                "supervisor",
            )
    else:
        outside_name = str(body.get("outside_name") or "").strip()
        outside_license = str(body.get("outside_license_type") or "").strip()
        if not outside_name:
            raise SupervisionError("Enter the outside supervisor's name.", "outside_name")
        if not outside_license:
            raise SupervisionError("Enter the outside supervisor's license type.", "outside_license")
        paid = str(body.get("outside_paid") or "").strip().lower()
        if paid not in {"", "yes", "no"}:
            raise SupervisionError("Choose yes, no, or leave paid blank.", "outside_paid")
        outside_paid = paid
    relationship_type = str(body.get("relationship_type") or "").strip().lower()
    if relationship_type not in _RELATIONSHIP_TYPES:
        raise SupervisionError("Choose licensure, billing, or both.", "relationship_type")
    started, ended = _dates(
        str(body.get("started_on") or ""),
        str(body.get("ended_on") or ""),
        start_field="started_on",
        end_field="ended_on",
        start_label="start date",
    )
    relationship_id = str(body.get("id") or "").strip() or ("rel-" + uuid.uuid4().hex[:12])
    existing = next(
        (
            item
            for item in (row.get("supervisor_relationships") or [])
            if isinstance(item, dict) and item.get("id") == relationship_id
        ),
        None,
    )
    if body.get("id") and existing is None:
        raise SupervisionError("That supervisor relationship is not on file.", "supervisee")
    prepared = {
        "id": relationship_id,
        "subject_id": subject_id,
        "supervisor_kind": kind,
        "supervisor_subject_id": supervisor_id,
        "outside_name": outside_name,
        "outside_license_type": outside_license,
        "outside_paid": outside_paid,
        "relationship_type": relationship_type,
        "started_on": started,
        "ended_on": ended,
        "note": str(body.get("note") or "").strip(),
    }
    previous = existing or {}
    name_changed = str(previous.get("outside_name") or "") != outside_name
    diff = {
        "relationship_type": {"old": str(previous.get("relationship_type") or ""), "new": relationship_type},
        "started_on": {"old": str(previous.get("started_on") or ""), "new": started},
        "ended_on": {"old": str(previous.get("ended_on") or ""), "new": ended},
        "supervisor_kind": {"old": str(previous.get("supervisor_kind") or ""), "new": kind},
        "supervisor_subject_id": {"old": str(previous.get("supervisor_subject_id") or ""), "new": supervisor_id},
        "outside_license_type": {"old": str(previous.get("outside_license_type") or ""), "new": outside_license},
        "outside_paid": {"old": str(previous.get("outside_paid") or ""), "new": outside_paid},
        "outside_name_changed": name_changed,
    }
    return prepared, diff


def prepare_approval(row: dict[str, Any], body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    relationship_id = str(body.get("relationship_id") or "").strip()
    relationship = next(
        (
            item
            for item in (row.get("supervisor_relationships") or [])
            if isinstance(item, dict) and item.get("id") == relationship_id
        ),
        None,
    )
    if relationship is None:
        raise SupervisionError("Choose the supervision relationship this approval belongs to.", "relationship")
    if str(relationship.get("relationship_type") or "") not in {"billing", "both"}:
        raise SupervisionError(
            "Payer approval is only for a billing relationship. Change the relationship to billing or both.",
            "relationship_type",
        )
    program = str(body.get("program") or "").strip().lower()
    if program not in _PROGRAMS:
        raise SupervisionError("Choose Medicare, MA / PerformCare, or Other.", "program")
    status = str(body.get("status") or "not_approved").strip().lower() or "not_approved"
    if status not in _APPROVAL_STATUS:
        raise SupervisionError("Choose Not approved, Pending, or Approved.", "approval_status")
    if program == "medicare" and status == "approved" and not is_physician_license(supervisor_license(row, relationship)):
        raise SupervisionError(MEDICARE_REFUSAL, "approval_status")
    effective_raw = str(body.get("effective_on") or "")
    ended_raw = str(body.get("ended_on") or "")
    if status == "approved":
        effective, ended = _dates(
            effective_raw,
            ended_raw,
            start_field="effective_on",
            end_field="approval_ended_on",
            start_label="date the approval starts",
        )
    else:
        try:
            effective = parse_calendar_date(effective_raw)
            ended = parse_calendar_date(ended_raw)
        except ValueError as exc:
            raise SupervisionError(str(exc), "effective_on") from exc
        if effective and ended and calendar_date(ended) < calendar_date(effective):
            raise SupervisionError("The end date cannot be before the start date.", "approval_ended_on")
    approval_id = str(body.get("id") or "").strip() or ("appr-" + uuid.uuid4().hex[:12])
    existing = next(
        (item for item in (row.get("payer_approvals") or []) if isinstance(item, dict) and item.get("id") == approval_id),
        None,
    )
    if body.get("id") and existing is None:
        raise SupervisionError("That payer approval is not on file.", "program")
    note = str(body.get("attestation_note") or "").strip()
    prepared = {
        "id": approval_id,
        "relationship_id": relationship_id,
        "program": program,
        "status": status,
        "effective_on": effective,
        "ended_on": ended,
        "attestation_note": note,
    }
    previous = existing or {}
    diff = {
        "program": {"old": str(previous.get("program") or ""), "new": program},
        "status": {"old": str(previous.get("status") or ""), "new": status},
        "effective_on": {"old": str(previous.get("effective_on") or ""), "new": effective},
        "ended_on": {"old": str(previous.get("ended_on") or ""), "new": ended},
        "attestation_changed": str(previous.get("attestation_note") or "") != note,
    }
    return prepared, diff


def _name(row: dict[str, Any], subject_id: str) -> str:
    subject = (row.get("subjects") or {}).get(subject_id)
    if isinstance(subject, dict):
        return str(subject.get("name") or "")
    return ""


def public_relationship(row: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    kind = str(item.get("supervisor_kind") or "")
    if kind == "staff":
        supervisor = _name(row, str(item.get("supervisor_subject_id") or ""))
        license_type = supervisor_license(row, item)
    else:
        supervisor = str(item.get("outside_name") or "")
        license_type = str(item.get("outside_license_type") or "")
    return {
        "id": item.get("id") or "",
        "subject_id": item.get("subject_id") or "",
        "supervisee": _name(row, str(item.get("subject_id") or "")),
        "supervisor_kind": kind,
        "kind_label": "On staff" if kind == "staff" else "Outside",
        "supervisor_subject_id": item.get("supervisor_subject_id") or "",
        "supervisor": supervisor,
        "license_type": license_type,
        "outside_paid": item.get("outside_paid") or "",
        "relationship_type": item.get("relationship_type") or "",
        "relationship_label": _RELATIONSHIP_TYPES.get(str(item.get("relationship_type") or ""), ""),
        "started_on": item.get("started_on") or "",
        "ended_on": item.get("ended_on") or "",
        "note": item.get("note") or "",
        "current": _covers(str(item.get("started_on") or ""), str(item.get("ended_on") or ""), _today()),
    }


def public_approval(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id") or "",
        "relationship_id": item.get("relationship_id") or "",
        "program": item.get("program") or "",
        "program_label": _PROGRAMS.get(str(item.get("program") or ""), ""),
        "status": item.get("status") or "not_approved",
        "status_label": _APPROVAL_STATUS.get(str(item.get("status") or ""), "Not approved"),
        "effective_on": item.get("effective_on") or "",
        "ended_on": item.get("ended_on") or "",
        "attestation_note": item.get("attestation_note") or "",
        "proof_filename": item.get("proof_filename") or "",
        "has_proof": bool(str(item.get("proof_sha256") or "").strip()),
    }


def supervision_view(row: dict[str, Any]) -> dict[str, Any]:
    from app.credentialing.matrix import is_prelicensed

    today = _today()
    clinicians = [
        item
        for item in (row.get("subjects") or {}).values()
        if isinstance(item, dict) and item.get("kind") == "clinician" and not item.get("archived") and item.get("active", True) is not False
    ]
    clinicians.sort(key=lambda item: str(item.get("name") or "").casefold())
    visible_ids = {str(item.get("id") or "") for item in clinicians}
    relationships = [
        public_relationship(row, item)
        for item in (row.get("supervisor_relationships") or [])
        if isinstance(item, dict) and str(item.get("subject_id") or "") in visible_ids
    ]
    visible_relationships = {item["id"] for item in relationships}
    approvals = [
        public_approval(item)
        for item in (row.get("payer_approvals") or [])
        if isinstance(item, dict) and str(item.get("relationship_id") or "") in visible_relationships
    ]
    current_ids = {item["subject_id"] for item in relationships if item.get("current")}
    gaps = []
    for subject in clinicians:
        if is_prelicensed(str(subject.get("license_type") or "")) is not True:
            continue
        if str(subject.get("id") or "") in current_ids:
            continue
        gaps.append({"subject_id": subject.get("id") or "", "name": subject.get("name") or ""})
    return {
        "note": (
            "This is our record of the supervisor and of any payer approval someone entered. "
            "It is not confirmation that Medicare, PerformCare, or Medicaid approved billing."
        ),
        "supervisees": [
            {"id": item.get("id") or "", "name": item.get("name") or "", "license_type": item.get("license_type") or ""}
            for item in clinicians
        ],
        "supervisors": [
            {"id": item.get("id") or "", "name": item.get("name") or "", "license_type": item.get("license_type") or ""}
            for item in clinicians
            if is_independent_license(str(item.get("license_type") or ""))
        ],
        "relationships": relationships,
        "approvals": approvals,
        "gaps": gaps,
        "today": today.isoformat(),
    }


def _today(now: Optional[datetime] = None) -> date:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(EASTERN).date()


def _due(day: date) -> str:
    local = datetime(day.year, day.month, day.day, 12, 0, tzinfo=EASTERN)
    return local.astimezone(timezone.utc).isoformat()


def home_items(row: dict[str, Any], *, now: Optional[datetime] = None) -> dict[str, dict[str, str]]:
    """Home rows for missing supervisors and approvals that are due or already ended.

    Later approvals stay on the supervision list and are omitted here until they
    fall inside the Home window.
    """
    from app.credentialing.matrix import is_prelicensed

    today = _today(now)
    window = today + timedelta(days=7)
    desired: dict[str, dict[str, str]] = {}
    relationships = [item for item in (row.get("supervisor_relationships") or []) if isinstance(item, dict)]
    current = {
        str(item.get("subject_id") or "")
        for item in relationships
        if _covers(str(item.get("started_on") or ""), str(item.get("ended_on") or ""), today)
    }
    for subject in (row.get("subjects") or {}).values():
        if not isinstance(subject, dict) or subject.get("kind") != "clinician" or subject.get("archived"):
            continue
        if subject.get("active", True) is False:
            continue
        if is_prelicensed(str(subject.get("license_type") or "")) is not True:
            continue
        subject_id = str(subject.get("id") or "")
        if subject_id in current:
            continue
        desired["gap:" + subject_id] = {
            "title": "No supervisor on file for " + str(subject.get("name") or "this clinician"),
            "due_at": _due(today),
            "href": HOME_HREF,
        }
    named = {str(item.get("id") or ""): item for item in relationships}
    subjects = row.get("subjects") or {}
    for approval in row.get("payer_approvals") or []:
        if not isinstance(approval, dict) or str(approval.get("status") or "") != "approved":
            continue
        ended = calendar_date(str(approval.get("ended_on") or ""))
        if ended is None or ended > window:
            continue
        relationship = named.get(str(approval.get("relationship_id") or ""))
        subject_id = str((relationship or {}).get("subject_id") or "")
        subject = subjects.get(subject_id) if isinstance(subjects.get(subject_id), dict) else None
        if subject is None or subject.get("archived") or subject.get("active", True) is False:
            continue
        supervisee = _name(row, subject_id)
        label = _PROGRAMS.get(str(approval.get("program") or ""), "Payer")
        desired["approval:" + str(approval.get("id") or "")] = {
            "title": f"{label} approval for {supervisee or 'a clinician'} ends {ended.isoformat()}",
            "due_at": _due(ended),
            "href": HOME_HREF,
        }
    return desired


def sync_supervisor_home(practice_id: str, owner_user_id: str, *, now: Optional[datetime] = None) -> None:
    """Open Home items that match the records, and clear ones the records no longer support."""
    from app.credentialing.store import credentialing_store
    from app.platform.due import due_engine

    _, row = credentialing_store._load_practice(practice_id)
    desired = home_items(row, now=now)
    open_items = [item for item in due_engine.list_open(practice_id) if item.source == SOURCE]
    by_ref = {item.source_ref: item for item in open_items}
    for ref, item in desired.items():
        current = by_ref.get(ref)
        if current and current.title == item["title"] and current.due_at == item["due_at"] and current.href == item["href"]:
            continue
        due_engine.upsert(
            practice_id=practice_id,
            domain="credentialing",
            source=SOURCE,
            title=item["title"],
            owner_user_id=owner_user_id,
            due_at=item["due_at"],
            href=item["href"],
            source_ref=ref,
            status="open",
        )
    for ref in set(by_ref) - set(desired):
        due_engine.complete(practice_id=practice_id, source=SOURCE, source_ref=ref)
