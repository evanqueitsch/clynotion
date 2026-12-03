"""Lobby HTTP routes. Responses never include a client name."""

from __future__ import annotations

import csv
import io
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.access.resolve import assigned_role_id, is_owner
from app.auth import CurrentUser
from app.compliance.audit_chain import note, verify_chain
from app.lobby.normalize import normalize_name
from app.lobby.service import (
    THANKS,
    _clinician_for_user,
    acknowledge,
    alert_log_text,
    check_in,
    correct_session,
    eastern_clock,
    end_session,
    list_sessions,
    match_clinician,
    start_later,
    start_session,
    visible_alerts,
)
from app.lobby.store import client_hmac, lobby_store
from app.lobby import service as lobby_service

router = APIRouter()
DEVICE_COOKIE = "lobby_device"

_ID = ("client id", "client_id", "clientid", "simplepractice id", "sp client id")
_FIRST = ("first name", "first", "firstname", "client first name")
_LAST = ("last name", "last", "lastname", "client last name")
_DOB = ("date of birth", "dob", "birth date", "birthdate", "client date of birth")
_CLIN = ("assigned clinician", "clinician", "provider", "clinician name", "assigned to")
_MA = ("ma", "ma flag", "medicare advantage")


def _admin(user: CurrentUser) -> None:
    if is_owner(user) or assigned_role_id(user) == "admin":
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


def _audit_reader(user: CurrentUser) -> None:
    if is_owner(user) or assigned_role_id(user) in {"admin", "practice_owner"}:
        return
    raise HTTPException(status_code=403, detail="You do not have access to that.")


def _column(fieldnames: list[str], options: tuple[str, ...]) -> str:
    folded = {name.strip().lower(): name for name in fieldnames}
    for option in options:
        if option in folded:
            return folded[option]
    return ""


def _cell(row: dict[str, str], column: str) -> str:
    if not column:
        return ""
    return (row.get(column) or "").strip()


def _yes(value: str) -> bool:
    return value.strip().lower() in {"1", "y", "yes", "true", "ma"}


class MapBody(BaseModel):
    labels: dict[str, str] = Field(default_factory=dict)


class MaBody(BaseModel):
    ma: bool


class ActiveBody(BaseModel):
    active: bool


class PairBody(BaseModel):
    name: str = "Lobby iPad"


class KioskPairBody(BaseModel):
    code: str


class CheckInBody(BaseModel):
    first: str = ""
    last: str = ""
    dob: str = ""


class CorrectBody(BaseModel):
    field: str
    value: str
    reason: str


def _import_csv(practice_id: str, text: str) -> dict[str, Any]:
    reader = csv.DictReader(io.StringIO(text))
    names = list(reader.fieldnames or [])
    if not names:
        raise HTTPException(status_code=400, detail="The CSV needs a header row.")
    id_col = _column(names, _ID)
    first_col = _column(names, _FIRST)
    last_col = _column(names, _LAST)
    dob_col = _column(names, _DOB)
    clin_col = _column(names, _CLIN)
    ma_col = _column(names, _MA)
    if not all((id_col, first_col, last_col, dob_col)):
        raise HTTPException(status_code=400, detail="The CSV needs client ID, first name, last name, and date of birth columns.")
    previous = {item["client_id"] for item in lobby_store.clients(practice_id)}
    key = lobby_store.hmac_key(practice_id)
    imported = updated = unmatched = skipped = 0
    labels: dict[str, int] = {}
    clients: list[dict[str, Any]] = []
    for row in reader:
        client_id = _cell(row, id_col)
        first = _cell(row, first_col)
        last = _cell(row, last_col)
        dob = _cell(row, dob_col)
        clinician = _cell(row, clin_col)
        if not client_id or not first or not last or not dob:
            skipped += 1
            continue
        try:
            digest = client_hmac(key, first, last, dob)
        except ValueError:
            skipped += 1
            continue
        clinician_id = match_clinician(practice_id, clinician)
        label = "" if clinician_id or not clinician else normalize_name(clinician)[:80]
        if client_id in previous:
            updated += 1
        else:
            imported += 1
        if label:
            unmatched += 1
            labels[label] = labels.get(label, 0) + 1
        clients.append(
            {
                "client_id": client_id[:40],
                "name_hmac": digest,
                "clinician_id": clinician_id,
                "clinician_label": label,
                "ma": _yes(_cell(row, ma_col)),
                "active": True,
            }
        )
    lobby_store.replace_clients(practice_id, clients)
    note(
        practice_id,
        action="lobby_roster_upload",
        object_type="lobby_roster",
        object_id="roster",
        diff={"imported": imported, "updated": updated, "unmatched_clinicians": unmatched, "skipped": skipped},
    )
    return {
        "imported": imported,
        "updated": updated,
        "unmatched_clinicians": unmatched,
        "skipped": skipped,
        "labels": [{"label": label, "rows": count} for label, count in sorted(labels.items())],
    }


@router.post("/lobby/roster")
async def upload_roster(user: CurrentUser, file: UploadFile = File(...)) -> dict[str, Any]:
    _admin(user)
    raw = await file.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="The CSV must be UTF-8 text.") from exc
    return _import_csv(user.practice_id, text)


@router.post("/lobby/roster/map")
def map_clinicians(user: CurrentUser, body: MapBody) -> dict[str, int]:
    _admin(user)
    applied = 0
    clients = lobby_store.clients(user.practice_id)
    for item in clients:
        label = item.get("clinician_label") or ""
        target = body.labels.get(label) if label else ""
        if target:
            item["clinician_id"] = target
            item["clinician_label"] = ""
            applied += 1
    lobby_store.replace_clients(user.practice_id, clients)
    note(
        user.practice_id,
        action="lobby_roster_map",
        object_type="lobby_roster",
        object_id="roster",
        diff={"mapped": applied},
    )
    return {"mapped": applied}


@router.get("/lobby/roster")
def get_roster(user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    people = [
        {"id": person.clinician_id, "name": person.display_name, "email": person.email}
        for person in lobby_service._clinicians(user.practice_id)
    ]
    clients = [
        {
            "client_id": item["client_id"],
            "clinician_id": item.get("clinician_id") or "",
            "clinician_label": item.get("clinician_label") or "",
            "ma": bool(item.get("ma")),
            "active": bool(item.get("active", True)),
        }
        for item in lobby_store.clients(user.practice_id)
    ]
    return {"count": len(clients), "clients": clients, "clinicians": people}


@router.post("/lobby/clients/{client_id}/ma")
def set_ma(user: CurrentUser, client_id: str, body: MaBody) -> dict[str, Any]:
    _admin(user)
    updated = lobby_store.update_client(user.practice_id, client_id, ma=body.ma)
    if updated is None:
        raise HTTPException(status_code=404, detail="That client ID is not on the list.")
    note(
        user.practice_id,
        action="lobby_ma_set",
        object_type="lobby_roster",
        object_id=client_id[:40],
        diff={"client_id": client_id[:40], "ma": body.ma},
    )
    return {"client_id": client_id, "ma": body.ma}


@router.post("/lobby/clients/{client_id}/active")
def set_active(user: CurrentUser, client_id: str, body: ActiveBody) -> dict[str, Any]:
    _admin(user)
    updated = lobby_store.update_client(user.practice_id, client_id, active=body.active)
    if updated is None:
        raise HTTPException(status_code=404, detail="That client ID is not on the list.")
    return {"client_id": client_id, "active": body.active}


@router.post("/lobby/devices/code")
def create_pairing_code(user: CurrentUser, body: PairBody) -> dict[str, str]:
    _admin(user)
    code = secrets.token_hex(3).upper()
    expires = (datetime.now() + timedelta(minutes=15)).astimezone().isoformat()
    lobby_store.add_pairing(user.practice_id, code, body.name.strip() or "Lobby iPad", expires)
    return {"code": code, "expires": expires}


@router.get("/lobby/devices")
def list_devices(user: CurrentUser) -> dict[str, Any]:
    _admin(user)
    return {"devices": lobby_store.public_devices(user.practice_id)}


@router.post("/lobby/devices/{device_id}/revoke")
def revoke_device(user: CurrentUser, device_id: str) -> dict[str, bool]:
    _admin(user)
    if not lobby_store.revoke_device(user.practice_id, device_id):
        raise HTTPException(status_code=404, detail="That device is not on the list.")
    note(user.practice_id, action="lobby_device_revoked", object_type="lobby_device", object_id=device_id, diff={"device_id": device_id})
    return {"revoked": True}


def _device_cookie(response: Response, token: str, request: Request) -> None:
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=DEVICE_COOKIE,
        value=token,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=60 * 60 * 24 * 365,
        path="/",
    )


@router.post("/kiosk/pair")
def pair_kiosk(body: KioskPairBody, request: Request) -> Response:
    found = lobby_store.consume_pairing(body.code.strip().upper())
    if found is None:
        raise HTTPException(status_code=400, detail="That pairing code is not valid.")
    practice_id, name = found
    token = secrets.token_urlsafe(32)
    device = lobby_store.add_device(practice_id, name, token)
    lobby_store.touch_device(practice_id, device["id"], datetime.now(timezone.utc).isoformat(), [])
    note(practice_id, action="lobby_device_paired", object_type="lobby_device", object_id=device["id"], diff={"device_id": device["id"]})
    response = Response(content='{"paired":true}', media_type="application/json")
    _device_cookie(response, token, request)
    return response


def _require_device(request: Request) -> tuple[str, dict[str, Any]]:
    token = request.cookies.get(DEVICE_COOKIE) or ""
    found = lobby_store.device_for_token(token) if token else None
    if found is None:
        raise HTTPException(status_code=401, detail="This iPad is not paired. Ask an admin.")
    return found


@router.get("/kiosk/heartbeat")
def kiosk_heartbeat(request: Request) -> dict[str, bool]:
    token = request.cookies.get(DEVICE_COOKIE) or ""
    found = lobby_store.device_for_token(token) if token else None
    if found is None:
        raise HTTPException(status_code=401, detail="This iPad is not paired. Ask an admin.")
    return {"paired": True}


@router.post("/kiosk/check-in")
def kiosk_check_in(body: CheckInBody, request: Request) -> dict[str, str]:
    practice_id, device = _require_device(request)
    message = check_in(practice_id, device, body.first, body.last, body.dob)
    return {"message": message}


@router.get("/lobby/poll")
def poll_alerts(user: CurrentUser) -> dict[str, Any]:
    return {"alerts": visible_alerts(user.practice_id, user)}


def _call(fn):
    try:
        return fn()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="That session is not on the list.") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="You do not have access to that.") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="That time is not valid.") from exc


@router.post("/lobby/sessions/{session_id}/ack")
def post_ack(user: CurrentUser, session_id: str) -> dict[str, Any]:
    return _call(lambda: acknowledge(user.practice_id, user, session_id))


@router.post("/lobby/sessions/{session_id}/start")
def post_start(user: CurrentUser, session_id: str) -> dict[str, Any]:
    return _call(lambda: start_session(user.practice_id, user, session_id))


@router.post("/lobby/sessions/{session_id}/later")
def post_later(user: CurrentUser, session_id: str) -> dict[str, Any]:
    return _call(lambda: start_later(user.practice_id, user, session_id))


@router.post("/lobby/sessions/{session_id}/end")
def post_end(user: CurrentUser, session_id: str) -> dict[str, Any]:
    return _call(lambda: end_session(user.practice_id, user, session_id))


@router.post("/lobby/sessions/{session_id}/correct")
def post_correct(user: CurrentUser, session_id: str, body: CorrectBody) -> dict[str, Any]:
    return _call(lambda: correct_session(user.practice_id, user, session_id, body.field, body.value, body.reason))


@router.get("/lobby/sessions")
def get_sessions(
    user: CurrentUser,
    client_id: str = "",
    clinician: str = "",
    date: str = "",
    start: str = "",
    end: str = "",
    ma: str = "",
    status: str = "",
    scope: str = "",
) -> dict[str, Any]:
    mine = ""
    if scope == "mine":
        mine = _clinician_for_user(user.practice_id, user)
    elif not (is_owner(user) or assigned_role_id(user) == "admin"):
        mine = _clinician_for_user(user.practice_id, user)
    rows = list_sessions(
        user.practice_id,
        client_id=client_id.strip(),
        clinician=clinician.strip(),
        day=date.strip(),
        start=start.strip(),
        end=end.strip(),
        ma_only=ma.strip() in {"1", "true", "yes"},
        status=status.strip(),
        mine=mine,
    )
    return {"sessions": rows}


@router.get("/lobby/audit")
def get_audit(
    user: CurrentUser,
    client_id: str = "",
    clinician: str = "",
    date: str = "",
    start: str = "",
    end: str = "",
    ma: str = "",
    status: str = "",
    integrity: str = "",
) -> dict[str, Any]:
    _audit_reader(user)
    rows = list_sessions(
        user.practice_id,
        client_id=client_id.strip(),
        clinician=clinician.strip(),
        day=date.strip(),
        start=start.strip(),
        end=end.strip(),
        ma_only=ma.strip() in {"1", "true", "yes"},
        status=status.strip(),
    )
    for row in rows:
        row.pop("clinician_id", None)
    payload: dict[str, Any] = {"sessions": rows}
    if integrity.strip().lower() in {"1", "true", "yes"}:
        chain = verify_chain(user.practice_id)
        payload["integrity"] = {
            "ok": bool(chain.get("ok")),
            "checked": chain.get("checked", 0),
            "problem_count": chain.get("problem_count", 0),
        }
    return payload


@router.get("/lobby/audit.csv")
def get_audit_csv(
    user: CurrentUser,
    client_id: str = "",
    clinician: str = "",
    date: str = "",
    start: str = "",
    end: str = "",
    ma: str = "",
    status: str = "",
) -> Response:
    _audit_reader(user)
    rows = list_sessions(
        user.practice_id,
        client_id=client_id.strip(),
        clinician=clinician.strip(),
        day=date.strip(),
        start=start.strip(),
        end=end.strip(),
        ma_only=ma.strip() in {"1", "true", "yes"},
        status=status.strip(),
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "session_id",
        "client_id",
        "clinician_id",
        "clinician_name",
        "clinician_email",
        "ma",
        "device_id",
        "checked_in",
        "original_start",
        "corrected_start",
        "original_end",
        "corrected_end",
        "correction_reason",
        "corrected_by",
        "corrected_at",
        "duration_seconds",
        "status",
        "alerts",
    ])
    for row in rows:
        reasons, actors, whens = [], [], []
        corrected_start = ""
        corrected_end = ""
        for item in row.get("corrections") or []:
            reasons.append(item.get("reason") or "")
            actors.append(item.get("actor") or "")
            whens.append(eastern_clock(item.get("at") or ""))
            shown = eastern_clock(item.get("value") or "")
            if item.get("field") == "start":
                corrected_start = shown
            elif item.get("field") == "end":
                corrected_end = shown
        writer.writerow([
            row["id"],
            row["client_id"],
            row["clinician_id"],
            row.get("clinician_name") or "",
            row.get("clinician_email") or "",
            "yes" if row["ma"] else "no",
            row["device_id"],
            row["checked_in_display"],
            row.get("original_start_display") or "",
            corrected_start,
            row.get("original_end_display") or "",
            corrected_end,
            " | ".join(reasons),
            " | ".join(actors),
            " | ".join(whens),
            row["duration_seconds"],
            row["status"],
            row.get("alert_log") or alert_log_text(row.get("alerts") or []),
        ])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="lobby-sessions.csv"'},
    )
