"""Signed-in session limits. Idle time is read from settings; a missing value stays 15 minutes.

Nothing here rewrites credentialing records. The absolute cap is 12 hours from sign-in.
"""

from __future__ import annotations

import time
from typing import Any

IDLE_DEFAULT_MINUTES = 15
IDLE_MIN_MINUTES = 5
IDLE_MAX_MINUTES = 60
ABSOLUTE_SECONDS = 60 * 60 * 12
WARN_SECONDS = 60


def clamp_idle_minutes(value: Any) -> int:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return IDLE_DEFAULT_MINUTES
    if minutes < IDLE_MIN_MINUTES or minutes > IDLE_MAX_MINUTES:
        raise ValueError("Idle sign-out must be between 5 and 60 minutes.")
    return minutes


def idle_minutes(practice_id: str) -> int:
    from app.compliance.store import compliance_store

    raw = compliance_store.settings(practice_id).get("idle_minutes")
    if raw in (None, ""):
        return IDLE_DEFAULT_MINUTES
    try:
        return clamp_idle_minutes(raw)
    except ValueError:
        return IDLE_DEFAULT_MINUTES


def session_view(practice_id: str) -> dict[str, int]:
    minutes = idle_minutes(practice_id)
    return {
        "idle_minutes": minutes,
        "idle_seconds": minutes * 60,
        "warn_seconds": WARN_SECONDS,
        "absolute_seconds": ABSOLUTE_SECONDS,
    }


def rejection(payload: dict[str, Any], practice_id: str, *, now: int | None = None) -> str:
    """Return idle, absolute, or '' ."""
    moment = int(time.time() if now is None else now)
    issued = int(payload.get("iat") or 0)
    last = int(payload.get("la") or issued)
    if not issued or moment - issued >= ABSOLUTE_SECONDS:
        return "absolute"
    if moment - last >= idle_minutes(practice_id) * 60:
        return "idle"
    return ""
