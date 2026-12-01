"""Payer eligibility for one date, read from credentialing records.

Status words come from the stored enrollment. They are not a claim that a
payer has approved billing. PROMISe specialty and group assignment stay blank
until someone saves them. No supervised-billing arrangement is created here.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Optional

from app.dates import calendar_date

_INDEPENDENT = {"lcsw", "lpc", "lmft", "psychologist", "psyd", "md", "do"}
_RESTRICTED = {"medicare", "ma", "performcare"}
_NOT_ELIGIBLE = "The credentialing record marks this as not eligible to bill this insurance."
_EXPLICIT = {"medicare": "Medicare", "ma": "MA", "performcare": "PerformCare", "other": "Other"}
_FROM_TYPE = {
    "medicare": ("medicare", "Medicare"),
    "medicaid_mco": ("ma", "Medicaid MCO"),
    "chip": ("", "CHIP"),
    "commercial": ("", "Commercial"),
    "tricare": ("", "Tricare"),
    "eap": ("", "EAP"),
}
WINDOWS = {"address": 30, "adverse_action": 30, "ownership": 90}


def program_for(payer: dict[str, Any]) -> dict[str, Any]:
    """Plain program for the matrix. A saved Billing program wins. A blank one uses type.

    This does not write billing_program. Unknown or blank type stays unset.
    """
    stored = str(payer.get("billing_program") or "").strip().lower()
    if stored in _EXPLICIT:
        return {"rule": stored, "label": _EXPLICIT[stored], "known": True}
    kind = str(payer.get("type") or "").strip().lower()
    if kind in _FROM_TYPE:
        rule, label = _FROM_TYPE[kind]
        return {"rule": rule, "label": label, "known": True}
    return {"rule": "", "label": "", "known": False}


def is_prelicensed(license_type: str) -> Optional[bool]:
    """True, False, or None when the license type is blank."""
    raw = (license_type or "").strip()
    if not raw:
        return None
    folded = raw.casefold()
    tokens = set(re.findall(r"[a-z0-9]+", folded))
    if "pre" in folded and "licen" in folded:
        return True
    if "lsw" in tokens and "lcsw" not in tokens:
        return True
    if tokens & {"lapc", "lamft", "intern", "associate", "supervisee", "prelicensed"}:
        return True
    if tokens & _INDEPENDENT or "lcsw" in tokens:
        return False
    return False


def _arrangement_on_file(row: dict[str, Any], subject_id: str, program: str, on: date) -> bool:
    for item in row.get("supervised_arrangements") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("subject_id") or "") != subject_id:
            continue
        if str(item.get("program") or "") != program or str(item.get("status") or "") != "approved":
            continue
        approved = calendar_date(str(item.get("approved_on") or ""))
        if approved is not None and approved <= on:
            return True
    return False


def _view_for(enrollment: dict[str, Any], on: date) -> str:
    status = str(enrollment.get("status") or "unknown")
    effective = calendar_date(str(enrollment.get("effective_on") or ""))
    expires = calendar_date(str(enrollment.get("expires_on") or ""))
    if not enrollment or status in {"", "unknown"}:
        return "not_recorded"
    if expires is not None and expires < on:
        return "expired"
    if status == "not_eligible":
        return "not_billable"
    if status == "pending" or status == "needs_review" or (effective is not None and effective > on):
        return "pending"
    if status == "in_network" and effective is not None and effective <= on:
        return "enrolled"
    if status == "in_network" and effective is None:
        return "pending"
    return "not_recorded"


def matrix_for(practice_id: str, on: date) -> dict[str, Any]:
    from app.credentialing.store import credentialing_store

    _, row = credentialing_store._load_practice(practice_id)
    clinicians = [
        item
        for item in (row.get("subjects") or {}).values()
        if isinstance(item, dict) and item.get("kind") == "clinician" and not item.get("archived") and item.get("active", True) is not False
    ]
    payers = [
        item
        for item in (row.get("payers") or {}).values()
        if isinstance(item, dict) and not item.get("archived")
    ]
    clinicians.sort(key=lambda item: str(item.get("name") or "").casefold())
    payers.sort(key=lambda item: str(item.get("name") or "").casefold())
    cells = []
    for subject in clinicians:
        pre = is_prelicensed(str(subject.get("license_type") or ""))
        for payer in payers:
            key = f"{subject.get('id')}|{payer.get('id')}"
            enrollment = (row.get("enrollments") or {}).get(key) or {}
            if not isinstance(enrollment, dict):
                enrollment = {}
            chosen = program_for(payer)
            program = chosen["rule"]
            view = _view_for(enrollment, on)
            reason = ""
            if pre is True and program in _RESTRICTED and not _arrangement_on_file(row, str(subject.get("id") or ""), program, on):
                view = "not_billable"
                reason = (
                    "Not billable. Pre-licensed clinicians cannot bill Medicare or MA/PerformCare "
                    "unless an approved supervised arrangement is on file. None is on file."
                )
            elif view == "not_billable":
                reason = _NOT_ELIGIBLE
            elif pre is None:
                reason = "License type is not on file."
            elif pre is True and not chosen["known"]:
                reason = "Payer program is not set, so the Medicare and MA rules were not applied."
            cells.append(
                {
                    "subject_id": subject.get("id") or "",
                    "clinician": subject.get("name") or "",
                    "payer_id": payer.get("id") or "",
                    "payer": payer.get("name") or "",
                    "billing_program": str(payer.get("billing_program") or ""),
                    "program": chosen["label"],
                    "status": view,
                    "reason": reason,
                    "license_type": subject.get("license_type") or "",
                    "promise_specialty": subject.get("promise_specialty") or "",
                    "group_assignment": subject.get("group_assignment") or "",
                    "service_location": subject.get("service_address") or "",
                    "effective_on": str(enrollment.get("effective_on") or ""),
                    "due_on": str(enrollment.get("expires_on") or enrollment.get("next_follow_up") or ""),
                }
            )
    return {
        "on": on.isoformat(),
        "note": (
            "Status is the credentialing enrollment record. It is not a claim that Medicaid, "
            "Medicare, or another payer has approved billing. PROMISe specialty and group assignment "
            "stay blank until they are entered."
        ),
        "cells": cells,
    }


def change_has_proof(practice_id: str, change_id: str) -> bool:
    from app.credentialing.store import credentialing_store

    found = next((item for item in credentialing_store.reportable_changes(practice_id) if item.get("id") == change_id), None)
    return bool(found and str(found.get("proof_sha256") or "").strip())
