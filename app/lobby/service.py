"""Check-in, alerts, and sessions. Client names are never written."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.access.resolve import assigned_role_id, is_owner
from app.auth import User
from app.clinicians import clinician_store
from app.compliance.audit_chain import note
from app.lobby.normalize import normalize_name
from app.lobby.store import client_hmac, lobby_store

EASTERN = ZoneInfo("America/New_York")
MISS_AFTER = timedelta(minutes=5)
RATE_LIMIT = 6
RATE_WINDOW = timedelta(minutes=10)
THANKS = "Thanks, you're checked in. Please have a seat."


def _now(moment: Optional[datetime] = None) -> datetime:
    current = moment or datetime.now(EASTERN)
    if current.tzinfo is None:
        return current.replace(tzinfo=EASTERN)
    return current.astimezone(EASTERN)


def _iso(moment: datetime) -> str:
    return _now(moment).isoformat()


def eastern_clock(iso: str) -> str:
    if not iso:
        return ""
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    moment = _now(moment)
    hour = moment.hour % 12 or 12
    ampm = "AM" if moment.hour < 12 else "PM"
    return f"{moment.strftime('%b')} {moment.day}, {moment.year}, {hour}:{moment.minute:02d} {ampm} ET"


def _audit(practice_id: str, action: str, object_id: str, diff: dict[str, Any]) -> None:
    safe = {}
    for key, value in diff.items():
        if isinstance(value, str) and len(value) > 180:
            value = value[:180]
        safe[key] = value
    note(
        practice_id,
        action=action,
        object_type="lobby_session",
        object_id=object_id[:120],
        diff=safe,
    )


def _clinicians(practice_id: str) -> list[Any]:
    return clinician_store.list_for_practice(practice_id)


def match_clinician(practice_id: str, label: str) -> str:
    text = normalize_name(label)
    email = (label or "").strip().lower()
    if not text and not email:
        return ""
    for person in _clinicians(practice_id):
        if email and email == (person.email or "").strip().lower():
            return person.clinician_id
        if text and text == normalize_name(person.display_name):
            return person.clinician_id
    return ""


def _find_client(practice_id: str, first: str, last: str, dob: str) -> Optional[dict[str, Any]]:
    try:
        digest = client_hmac(lobby_store.hmac_key(practice_id), first, last, dob)
    except ValueError:
        return None
    for item in lobby_store.clients(practice_id):
        if item.get("active") and item.get("name_hmac") == digest:
            return item
    return None


def _new_alert(sent_at: str) -> dict[str, str]:
    return {"id": "al-" + uuid.uuid4().hex[:12], "sent_at": sent_at, "status": "open", "closed_at": ""}


def check_in(
    practice_id: str,
    device: dict[str, Any],
    first: str,
    last: str,
    dob: str,
    *,
    now: Optional[datetime] = None,
) -> str:
    """Always returns the same sentence. Extra attempts over the rate limit are ignored."""
    moment = _now(now)
    attempts = [item for item in device.get("attempts") or [] if _parse(item) and moment - _parse(item) < RATE_WINDOW]
    if len(attempts) >= RATE_LIMIT:
        lobby_store.touch_device(practice_id, device["id"], _iso(moment), attempts)
        return THANKS
    attempts.append(_iso(moment))
    lobby_store.touch_device(practice_id, device["id"], _iso(moment), attempts)
    matched = _find_client(practice_id, first, last, dob)
    session: dict[str, Any] = {
        "client_id": matched.get("client_id") if matched else "",
        "unmatched": matched is None,
        "clinician_id": matched.get("clinician_id") if matched else "",
        "ma": bool(matched.get("ma")) if matched else False,
        "device_id": device["id"],
        "checked_in_at": _iso(moment),
        "started_at": "",
        "ended_at": "",
        "effective_start": "",
        "effective_end": "",
        "status": "alerting",
        "alerts": [_new_alert(_iso(moment))],
        "corrections": [],
    }
    stored = lobby_store.add_session(practice_id, session)
    _audit(
        practice_id,
        "lobby_checkin",
        stored["id"],
        {
            "client_id": stored["client_id"] or "unmatched",
            "ma": stored["ma"],
            "device_id": stored["device_id"],
            "unmatched": stored["unmatched"],
        },
    )
    _audit(practice_id, "lobby_alert_sent", stored["id"], {"client_id": stored["client_id"] or "unmatched", "n": 1})
    return THANKS


def _parse(iso: str) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return _now(datetime.fromisoformat(iso))
    except ValueError:
        return None


def _clinician_for_user(practice_id: str, user: User) -> str:
    email = (user.email or "").strip().lower()
    for person in _clinicians(practice_id):
        if email and email == (person.email or "").strip().lower():
            return person.clinician_id
    return ""


def _is_admin(user: User) -> bool:
    return is_owner(user) or assigned_role_id(user) == "admin"


def advance(practice_id: str, *, now: Optional[datetime] = None) -> None:
    """Miss an open alert after 5 minutes and flag a session left overnight. Does not close it."""
    moment = _now(now)
    sessions = lobby_store.sessions(practice_id)
    changed = False
    for session in sessions:
        if session.get("status") == "alerting":
            guard = 0
            while guard < 24:
                guard += 1
                alerts = session.get("alerts") or []
                current = alerts[-1] if alerts else None
                if not current or current.get("status") != "open":
                    break
                sent = _parse(current.get("sent_at") or "")
                if sent is None or moment - sent < MISS_AFTER:
                    break
                closed = sent + MISS_AFTER
                current["status"] = "missed"
                current["closed_at"] = _iso(closed)
                current["missed_at"] = current["closed_at"]
                _audit(
                    practice_id,
                    "lobby_alert_missed",
                    session["id"],
                    {
                        "client_id": session.get("client_id") or "unmatched",
                        "n": len(alerts),
                        "sent_at": current.get("sent_at") or "",
                        "missed_at": current["missed_at"],
                    },
                )
                nxt = _new_alert(_iso(closed))
                alerts.append(nxt)
                session["alerts"] = alerts
                _audit(practice_id, "lobby_alert_sent", session["id"], {"client_id": session.get("client_id") or "unmatched", "n": len(alerts)})
                changed = True
        anchor = _parse(session.get("started_at") or session.get("checked_in_at") or "")
        if (
            session.get("status") in {"alerting", "checked_in", "in_progress"}
            and anchor is not None
            and anchor.astimezone(EASTERN).date() < moment.astimezone(EASTERN).date()
        ):
            session["status"] = "needs_review"
            _audit(practice_id, "lobby_session_review", session["id"], {"client_id": session.get("client_id") or "unmatched"})
            changed = True
    if changed:
        lobby_store.save_sessions(practice_id, sessions)


def tick(moment: Optional[datetime] = None) -> None:
    for practice_id in lobby_store.practice_ids():
        advance(practice_id, now=moment)


def visible_alerts(practice_id: str, user: User, *, now: Optional[datetime] = None) -> list[dict[str, Any]]:
    advance(practice_id, now=now)
    mine = _clinician_for_user(practice_id, user)
    admin = _is_admin(user)
    found = []
    for session in lobby_store.sessions(practice_id):
        if session.get("status") != "alerting":
            continue
        alerts = session.get("alerts") or []
        current = alerts[-1] if alerts else None
        if not current or current.get("status") != "open":
            continue
        if session.get("unmatched") or not session.get("clinician_id"):
            if not admin:
                continue
            text = (
                "A lobby check-in did not match a client. Please help at the front desk."
                if session.get("unmatched")
                else f"Your client {session.get('client_id')} has checked in"
            )
        else:
            if session.get("clinician_id") != mine:
                continue
            text = f"Your client {session.get('client_id')} has checked in"
        missed = [item for item in alerts if item.get("status") == "missed"]
        badge = ""
        if missed:
            count = len(missed)
            badge = f"Missed {count} {'time' if count == 1 else 'times'}, sent again at {eastern_clock(current.get('sent_at') or '')}"
        found.append(
            {
                "id": session["id"],
                "alert_id": current["id"],
                "text": text,
                "kind": "front_desk" if session.get("unmatched") else "session",
                "client_id": session.get("client_id") or "",
                "sent_at": current.get("sent_at") or "",
                "missed_count": len(missed),
                "badge": badge,
            }
        )
    return found


def _session(practice_id: str, session_id: str) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    sessions = lobby_store.sessions(practice_id)
    for item in sessions:
        if item.get("id") == session_id:
            return sessions, item
    return sessions, None


def _may_touch(practice_id: str, user: User, session: dict[str, Any]) -> None:
    if _is_admin(user):
        return
    mine = _clinician_for_user(practice_id, user)
    if mine and session.get("clinician_id") == mine and not session.get("unmatched"):
        return
    raise PermissionError("session")


def start_session(practice_id: str, user: User, session_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    moment = _now(now)
    sessions, session = _session(practice_id, session_id)
    if session is None:
        raise LookupError("session")
    _may_touch(practice_id, user, session)
    if session.get("unmatched"):
        raise RuntimeError("front desk only")
    if session.get("started_at") or session.get("status") == "in_progress":
        raise RuntimeError("already started")
    if session.get("status") not in {"alerting", "checked_in", "needs_review"}:
        raise RuntimeError("cannot start")
    session["started_at"] = _iso(moment)
    session["effective_start"] = session["started_at"]
    session["status"] = "in_progress"
    for alert in session.get("alerts") or []:
        if alert.get("status") == "open":
            alert["status"] = "started"
            alert["closed_at"] = _iso(moment)
    lobby_store.save_sessions(practice_id, sessions)
    _audit(practice_id, "lobby_session_started", session["id"], {"client_id": session.get("client_id") or "unmatched"})
    return _public_session(session, practice_id)


def start_later(practice_id: str, user: User, session_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    moment = _now(now)
    sessions, session = _session(practice_id, session_id)
    if session is None:
        raise LookupError("session")
    _may_touch(practice_id, user, session)
    if session.get("status") != "alerting":
        raise RuntimeError("cannot defer")
    session["status"] = "checked_in"
    for alert in session.get("alerts") or []:
        if alert.get("status") == "open":
            alert["status"] = "later"
            alert["closed_at"] = _iso(moment)
    lobby_store.save_sessions(practice_id, sessions)
    _audit(practice_id, "lobby_alert_later", session["id"], {"client_id": session.get("client_id") or "unmatched"})
    return _public_session(session, practice_id)


def acknowledge(practice_id: str, user: User, session_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Front-desk check-ins are acknowledged. They do not start a timer."""
    moment = _now(now)
    sessions, session = _session(practice_id, session_id)
    if session is None:
        raise LookupError("session")
    _may_touch(practice_id, user, session)
    if not session.get("unmatched"):
        raise RuntimeError("not a front desk check-in")
    if session.get("status") != "alerting":
        raise RuntimeError("already acknowledged")
    session["status"] = "acknowledged"
    session["acknowledged_at"] = _iso(moment)
    session["acknowledged_by"] = (user.email or user.username or "")[:180]
    for alert in session.get("alerts") or []:
        if alert.get("status") == "open":
            alert["status"] = "acknowledged"
            alert["closed_at"] = _iso(moment)
    lobby_store.save_sessions(practice_id, sessions)
    _audit(
        practice_id,
        "lobby_alert_acknowledged",
        session["id"],
        {"client_id": "unmatched", "by": session["acknowledged_by"], "at": session["acknowledged_at"]},
    )
    return _public_session(session, practice_id)


def end_session(practice_id: str, user: User, session_id: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    moment = _now(now)
    sessions, session = _session(practice_id, session_id)
    if session is None:
        raise LookupError("session")
    _may_touch(practice_id, user, session)
    if session.get("ended_at") or session.get("status") == "ended":
        raise RuntimeError("already ended")
    if session.get("status") not in {"in_progress", "needs_review"} or not session.get("started_at"):
        raise RuntimeError("not started")
    session["ended_at"] = _iso(moment)
    session["effective_end"] = session["ended_at"]
    session["status"] = "ended"
    lobby_store.save_sessions(practice_id, sessions)
    _audit(
        practice_id,
        "lobby_session_ended",
        session["id"],
        {"client_id": session.get("client_id") or "unmatched", "seconds": _duration(session)},
    )
    return _public_session(session, practice_id)


def correct_session(
    practice_id: str,
    user: User,
    session_id: str,
    field: str,
    value: str,
    reason: str,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    if field not in {"start", "end"}:
        raise RuntimeError("field")
    if not (reason or "").strip():
        raise RuntimeError("reason")
    moment = _now(now)
    corrected = _iso(datetime.fromisoformat(value))
    sessions, session = _session(practice_id, session_id)
    if session is None:
        raise LookupError("session")
    _may_touch(practice_id, user, session)
    original = session.get("started_at") if field == "start" else session.get("ended_at")
    if field == "start":
        session["effective_start"] = corrected
    else:
        session["effective_end"] = corrected
    session.setdefault("corrections", []).append(
        {
            "at": _iso(moment),
            "field": field,
            "original": original or "",
            "value": corrected,
            "reason": reason.strip()[:180],
            "actor": (user.email or user.username or "")[:180],
        }
    )
    lobby_store.save_sessions(practice_id, sessions)
    _audit(
        practice_id,
        "lobby_session_corrected",
        session["id"],
        {"field": field, "original": original or "", "value": corrected, "client_id": session.get("client_id") or "unmatched"},
    )
    return _public_session(session, practice_id)


def _duration(session: dict[str, Any]) -> int:
    start = _parse(session.get("effective_start") or session.get("started_at") or "")
    end = _parse(session.get("effective_end") or session.get("ended_at") or "")
    if start is None or end is None:
        return 0
    return max(0, int((end - start).total_seconds()))


def _staff_label(practice_id: str, clinician_id: str) -> tuple[str, str]:
    for person in _clinicians(practice_id):
        if person.clinician_id == clinician_id:
            return (person.display_name or "").strip(), (person.email or "").strip()
    return "", ""


def alert_log_text(alerts: list[dict[str, Any]]) -> str:
    """One clause per send, miss, and acceptance. A miss uses the time it was marked missed."""
    parts: list[str] = []
    for item in alerts or []:
        sent = eastern_clock(item.get("sent_at") or "")
        closed = eastern_clock(item.get("missed_at") or item.get("closed_at") or "")
        status = item.get("status") or ""
        if sent:
            parts.append(f"sent {sent}")
        if status == "missed" and closed:
            parts.append(f"missed {closed}")
        elif status in {"started", "later", "acknowledged"} and closed:
            parts.append(f"accepted {closed}")
    return "; ".join(parts)


def _public_session(session: dict[str, Any], practice_id: str = "") -> dict[str, Any]:
    name, email = _staff_label(practice_id, session.get("clinician_id") or "")
    return {
        "id": session.get("id") or "",
        "client_id": session.get("client_id") or "",
        "unmatched": bool(session.get("unmatched")),
        "clinician_id": session.get("clinician_id") or "",
        "clinician_name": name,
        "clinician_email": email,
        "ma": bool(session.get("ma")),
        "device_id": session.get("device_id") or "",
        "checked_in_at": session.get("checked_in_at") or "",
        "checked_in_display": eastern_clock(session.get("checked_in_at") or ""),
        "started_at": session.get("started_at") or "",
        "original_start_display": eastern_clock(session.get("started_at") or ""),
        "started_display": eastern_clock(session.get("effective_start") or session.get("started_at") or ""),
        "ended_at": session.get("ended_at") or "",
        "original_end_display": eastern_clock(session.get("ended_at") or ""),
        "ended_display": eastern_clock(session.get("effective_end") or session.get("ended_at") or ""),
        "duration_seconds": _duration(session),
        "status": session.get("status") or "",
        "acknowledged_at": session.get("acknowledged_at") or "",
        "acknowledged_by": session.get("acknowledged_by") or "",
        "acknowledged_display": eastern_clock(session.get("acknowledged_at") or ""),
        "alerts": list(session.get("alerts") or []),
        "alert_log": alert_log_text(session.get("alerts") or []),
        "corrections": list(session.get("corrections") or []),
        "corrected": bool(session.get("corrections")),
    }


def _clinician_matches(practice_id: str, session: dict[str, Any], clinician: str) -> bool:
    token = clinician.strip().lower()
    if token == (session.get("clinician_id") or "").lower():
        return True
    for person in _clinicians(practice_id):
        if person.clinician_id != session.get("clinician_id"):
            continue
        if token == (person.email or "").strip().lower():
            return True
        if token == normalize_name(person.display_name):
            return True
    return False


def list_sessions(
    practice_id: str,
    *,
    client_id: str = "",
    clinician: str = "",
    day: str = "",
    start: str = "",
    end: str = "",
    ma_only: bool = False,
    status: str = "",
    mine: str = "",
) -> list[dict[str, Any]]:
    rows = []
    for session in lobby_store.sessions(practice_id):
        if mine and session.get("clinician_id") != mine:
            continue
        if client_id and session.get("client_id") != client_id:
            continue
        if clinician and not _clinician_matches(practice_id, session, clinician):
            continue
        if ma_only and not session.get("ma"):
            continue
        if status and session.get("status") != status:
            continue
        checked = (session.get("checked_in_at") or "")[:10]
        if day and checked != day:
            continue
        if start and checked < start:
            continue
        if end and checked > end:
            continue
        rows.append(_public_session(session, practice_id))
    return rows
