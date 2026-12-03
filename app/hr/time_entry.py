"""Weekly hours collector (legacy alias OPS-6).

Hourly staff submit one total for the completed Monday–Friday before Thursday
payroll. The Saturday and Sunday after that Friday are included in the same
total. Payable minutes round up to the next 15 on read; raw minutes are stored
exactly. After the Thursday cutoff only Melissa (msmith@heart4change.org) may
fill or correct that payroll week. Summary-recipient changes do not grant that
authority.

No client identifiers, no punch clock, no payroll vendor. Design of record:
docs/modules/ops6-weekly-hours.md.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.auth import User, is_hr_admin
from app.clinicians import clinician_store
from app.crypto import decrypt_utf8, encrypt_utf8
from app.hr.hours_schedule import (
    CLOSED_WEEK_MESSAGE,
    DEFAULT_LOCKED_THROUGH_WEEK_ENDING,
    FIRST_LIVE_WEEK_ENDING,
    HoursSchedule,
    collection_friday,
    locked_through_sentence,
    on_schedule_minute,
    preview_sentence,
    schedule_for,
    short_week_range,
    week_is_closed,
)
from app.hr.time_email import (
    OPERATIONS_TEST_TO,
    as_test_copy,
    compose_reminder,
    compose_summary,
    coverage_sentence,
    sample_reminder_person,
    sample_rows,
)
from app.hr.time_mail import MailResult, safe_error_code, safe_provider_id

ET = ZoneInfo("America/New_York")

ENV_PERSIST = "ATTUNE_HR_TIME_PERSISTENCE"
ENV_PATH = "ATTUNE_HR_TIME_DATA_PATH"
DEFAULT_PATH = ".attune_data/hr_time.enc"

MELISSA_EMAIL = "msmith@heart4change.org"
TIME_ENTRY_URL = "https://clynotion.com/#time"
TIME_SELF_TEST_URL = "https://clynotion.com/#time-self-test"
SELF_TEST_BANNER = (
    "THIS IS A SELF-TEST for your signed-in account only. "
    "It is not a payroll submission, it does not change who is enabled, "
    "and it does not change the practice cutoff. "
    "Mail goes out only when you press Send, and each Send runs once."
)
CATEGORY_TOTAL = "total"
KNOWN_CATEGORIES: dict[str, str] = {CATEGORY_TOTAL: "Weekly total"}

# The stored total covers Monday through the following Sunday (7 days).
# Not an overtime policy.
MAX_WEEK_MINUTES = 7 * 24 * 60
SCHEDULE_V1 = 1  # legacy Saturday–Friday week, Friday cutoff
SCHEDULE_V2 = 2  # Monday–Friday workweek, Thursday payroll (retired)
SCHEDULE_V3 = 3  # Monday–Friday week, deadline day at 11:59 PM, business-day mail

_WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
HOURS_HELPER_TEXT = (
    "Enter the hours you already worked. "
    "If you worked the Saturday or Sunday after that Friday, include them here. "
    "Leave next week for next week."
)
HOURS_CAP_NOTE = (
    "Weekly totals are capped at 168:00 — every minute in the pay week. "
    "That is a physical limit so a typo cannot store an impossible week. "
    "It is not an overtime or payroll-policy cap; totals through 168:00 are accepted, including hours past 80."
)
CORRECTOR_NOTE_TAIL = "Changing the summary recipient does not change who may edit."
SCHEDULE_NOTE = (
    "Times use America/New_York, including daylight saving, and are honored to the minute. "
    "The scheduler must run every minute. A 15-minute poll would miss other minutes."
)

MAX_DELIVERY_ATTEMPTS = 3
DEFAULT_LEASE = timedelta(seconds=120)
DEFAULT_RETRY_BACKOFF = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=45),
)

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def reminder_due_phrase(weekday: int, hhmm: str) -> str:
    """Sentence used in the settings helper and in the reminder email."""
    match = _HHMM.fullmatch((hhmm or "").strip())
    if not match:
        raise ValueError("Time must be HH:MM in 24-hour form (any minute).")
    hour, minute = int(match.group(1)), int(match.group(2))
    clock_hour = hour % 12 or 12
    suffix = "AM" if hour < 12 else "PM"
    day = _WEEKDAY_NAMES[int(weekday)]
    return f"Weekly hours are due by {day} at {clock_hour}:{minute:02d} {suffix}."


def directory_updated_label(iso: str) -> str:
    """Human time in America/New_York, such as 'Nov 6, 2026, 2:00 PM ET'."""
    if not (iso or "").strip():
        return "not yet"
    local = _parse_iso(iso).astimezone(ET)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    month = _MONTH_ABBR[local.month - 1]
    return f"{month} {local.day}, {local.year}, {hour}:{local.minute:02d} {suffix} ET"


REMINDER_FIRST_SUBJECT = reminder_due_phrase(2, "09:00")
REMINDER_DUE_SUBJECT = reminder_due_phrase(3, "08:00")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_now_override: Optional[datetime] = None


class TimeAuthzError(PermissionError):
    """Caller is authenticated but may not perform this hours action."""


class NotFoundError(LookupError):
    """Resource is missing or not in this practice. Do not distinguish which."""


class TimeStoreError(RuntimeError):
    """Encrypted store could not be read. The file is left untouched."""

    def __init__(self) -> None:
        super().__init__(
            "Weekly hours store could not be read. It was not overwritten."
        )


def utcnow() -> datetime:
    if _now_override is not None:
        if _now_override.tzinfo is None:
            raise RuntimeError("clock must be timezone-aware")
        return _now_override
    return datetime.now(timezone.utc)


def set_clock(moment: Optional[datetime]) -> None:
    global _now_override
    _now_override = moment


def is_melissa(user: User) -> bool:
    return _email(user.email) == MELISSA_EMAIL


def can_manage_time(user: User) -> bool:
    """Settings and self-test. Admin or break-glass owner. Not Melissa's payroll right."""
    return is_hr_admin(user)


def _hours_admin(user: User) -> bool:
    """Melissa or an admin may enter or correct another person's week."""
    return is_melissa(user) or can_manage_time(user)


def _may_correct_locked(user: User, target: str, own: bool, week: date, now: datetime) -> bool:
    """Melissa may correct a locked week. An admin may correct someone else's past week."""
    if is_melissa(user):
        return True
    return can_manage_time(user) and not own and week < workweek_friday_for(now)


def _week_from_query(raw: str) -> date:
    """Monday, Friday, or any day in the workweek, as that week's Friday."""
    day = date.fromisoformat(str(raw).strip()[:10])
    monday = day - timedelta(days=day.weekday())
    return monday + timedelta(days=4)


def can_view_payroll(user: User) -> bool:
    """Payroll dashboard. Admin, or Melissa without making her an Admin."""
    from app.access.resolve import has_permission

    return is_hr_admin(user) or has_permission(user, "capability:payroll_dashboard")


def pay_week_ending(moment: datetime) -> date:
    """Friday of the Monday–Sunday collection that contains ``moment``.

    This is the same week, not the prior one. Thursday, November 19, 2026 is
    the week of Monday, November 16 through Friday, November 20.
    """
    return collection_friday(moment)


def entry_period(moment: datetime) -> tuple[date, bool]:
    """Return ``(workweek Friday, open before the default Friday 11:59 PM deadline)``."""
    friday = collection_friday(moment)
    spec = schedule_for(friday, 4)
    return friday, moment <= spec.deadline_at


def period_is_open(moment: datetime, week_ending: date, settings: "TimeSettings") -> bool:
    spec = _hours_spec(week_ending, settings)
    start = at_local(spec.week_start, "00:00")
    return start <= moment <= spec.window_end


def _hours_spec(week_ending: date, settings: "TimeSettings") -> HoursSchedule:
    return schedule_for(week_ending, getattr(settings, "deadline_weekday", 4))


def _locked_through_value(raw: object) -> str:
    """Friday key, or the default when the stored value is missing or not a Friday."""
    text = str(raw or "").strip()[:10]
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return DEFAULT_LOCKED_THROUGH_WEEK_ENDING.isoformat()
    if day.weekday() != 4:
        return DEFAULT_LOCKED_THROUGH_WEEK_ENDING.isoformat()
    return day.isoformat()


def locked_through_day(settings: Optional["TimeSettings"]) -> date:
    raw = getattr(settings, "locked_through_week_ending", "") if settings is not None else ""
    return date.fromisoformat(_locked_through_value(raw))


def week_closed_by_settings(week_ending: date, settings: Optional["TimeSettings"]) -> bool:
    return week_is_closed(week_ending, locked_through_day(settings))


def workweek_friday_for(moment: datetime) -> date:
    friday, _open = entry_period(moment)
    return friday


def pay_week_start(week_ending: date) -> date:
    """Monday of the displayed Monday–Friday workweek."""
    _require_friday(week_ending)
    return week_ending - timedelta(days=4)


def payroll_thursday(week_ending: date) -> date:
    _require_friday(week_ending)
    return week_ending + timedelta(days=6)


def coverage_end(week_ending: date) -> date:
    """Sunday after the workweek Friday. Those weekend hours belong here."""
    _require_friday(week_ending)
    return week_ending + timedelta(days=2)


def round_payable_minutes(raw_minutes: int) -> int:
    """Round raw minutes up to the next 15. Exact quarters stay put. 0 stays 0."""
    if raw_minutes < 0:
        raise ValueError("minutes cannot be negative")
    return ((raw_minutes + 14) // 15) * 15


def decimal_hours(rounded_minutes: int) -> str:
    return f"{rounded_minutes / 60:.2f}"


def clock_display(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    return f"{hours}:{mins:02d}"


def combine_hours_minutes(hours: int, minutes: int) -> int:
    if isinstance(hours, bool) or not isinstance(hours, int):
        raise ValueError("hours must be a whole number")
    if isinstance(minutes, bool) or not isinstance(minutes, int):
        raise ValueError("minutes must be a whole number")
    if hours < 0 or minutes < 0 or minutes > 59:
        raise ValueError("Enter whole hours and minutes from 0 to 59.")
    total = hours * 60 + minutes
    if total > MAX_WEEK_MINUTES:
        raise ValueError(
            "Weekly total cannot exceed 168:00 (every minute in the pay week). "
            "This is a physical cap, not an overtime policy."
        )
    return total


def normalize_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate category lines. v1 accepts only ``total``; the shape is the extension point."""
    if not lines:
        raise ValueError("at least one category line is required")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in lines:
        category = str(line.get("category") or "")
        if category not in KNOWN_CATEGORIES:
            raise ValueError(f"unknown hours category: {category}")
        if category in seen:
            raise ValueError(f"duplicate category: {category}")
        seen.add(category)
        minutes = line.get("minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
            raise ValueError("category minutes must be a non-negative integer")
        out.append({"category": category, "minutes": minutes})
    if sum(item["minutes"] for item in out) > MAX_WEEK_MINUTES:
        raise ValueError(
            "Weekly total cannot exceed 168:00 (every minute in the pay week)."
        )
    return out


def total_line(raw_minutes: int) -> list[dict[str, Any]]:
    return normalize_lines([{"category": CATEGORY_TOTAL, "minutes": raw_minutes}])


def line_minutes(lines: list[dict[str, Any]]) -> int:
    return sum(int(line["minutes"]) for line in lines)


def admin_url(week_ending: str, version: int = SCHEDULE_V2) -> str:
    return f"https://clynotion.com/#time-admin?week={week_ending}&v={int(version)}"


def staff_week_url(week_ending: date) -> str:
    """Deep link that opens this Monday–Friday on Weekly hours after sign-in."""
    monday = week_ending - timedelta(days=4)
    return f"https://clynotion.com/#time?week={monday.isoformat()}"


APPROVED_WEEK_MESSAGE = "Approved, ask an admin to change it."


def week_range_label(week_ending: date) -> str:
    start = pay_week_start(week_ending)
    return f"{_long_date(start)} – {_long_date(week_ending)}"


def _week_label(week_ending: str) -> str:
    try:
        return short_week_range(date.fromisoformat(str(week_ending)[:10]))
    except ValueError:
        return str(week_ending)


def deadline_label(moment: datetime) -> str:
    local = moment.astimezone(ET)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{_long_date(local.date())} at {hour}:{local.minute:02d} {suffix} ET"


def parse_hhmm(value: str) -> tuple[int, int]:
    match = _HHMM.fullmatch((value or "").strip())
    if not match:
        raise ValueError("Time must be HH:MM in 24-hour form (any minute).")
    return int(match.group(1)), int(match.group(2))


def parse_week_ending(raw: str) -> date:
    try:
        day = date.fromisoformat((raw or "")[:10])
    except ValueError as e:
        raise ValueError("week_ending must be a Friday (YYYY-MM-DD).") from e
    _require_friday(day)
    return day


def at_local(day: date, hhmm: str) -> datetime:
    """Wall time in America/New_York.

    Spring-forward gaps and fall-back overlaps follow zoneinfo (fold=0, the
    first occurrence). Default reminder and cutoff times are not in those hours.
    """
    hour, minute = parse_hhmm(hhmm)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


def legacy_date_for_weekday(week_ending: date, weekday: int) -> date:
    """Saturday–Friday mapping kept for schedule version 1 records."""
    _require_friday(week_ending)
    saturday = week_ending - timedelta(days=6)
    return saturday + timedelta(days=(weekday - 5) % 7)


def deadline_instant(week_ending: date, settings: "TimeSettings", version: int = SCHEDULE_V3) -> datetime:
    if int(version) == SCHEDULE_V1:
        day = legacy_date_for_weekday(week_ending, settings.summary_weekday)
        return at_local(day, settings.summary_time)
    return _hours_spec(week_ending, settings).deadline_at


@dataclass
class TimeSettings:
    practice_id: str
    participant_emails: list[str]
    deadline_weekday: int = 4  # Friday. Time is fixed at 11:59 PM Eastern.
    reminder_first_weekday: int = 3  # unused; kept so older rows still load
    reminder_first_time: str = "09:00"
    reminder_due_weekday: int = 4
    reminder_due_time: str = "08:00"
    summary_weekday: int = 4
    summary_time: str = "23:59"
    summary_recipient: str = MELISSA_EMAIL
    active_from_week: str = ""
    created_at: str = ""
    updated_at: str = ""
    schedule_version: int = SCHEDULE_V2
    schedule_migrated: bool = False
    automation_enabled: bool = False
    locked_through_week_ending: str = DEFAULT_LOCKED_THROUGH_WEEK_ENDING.isoformat()

    def to_dict(self) -> dict[str, Any]:
        return {
            "practice_id": self.practice_id,
            "participant_emails": list(self.participant_emails),
            "deadline_weekday": self.deadline_weekday,
            "locked_through_week_ending": self.locked_through_week_ending,
            "reminder_first_weekday": self.reminder_first_weekday,
            "reminder_first_time": self.reminder_first_time,
            "reminder_due_weekday": self.reminder_due_weekday,
            "reminder_due_time": self.reminder_due_time,
            "summary_weekday": self.summary_weekday,
            "summary_time": self.summary_time,
            "summary_recipient": self.summary_recipient,
            "active_from_week": self.active_from_week,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "schedule_version": self.schedule_version,
            "automation_enabled": self.automation_enabled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TimeSettings":
        """Keep the toggle, enabled people, and recipient. Deadline day becomes Friday unless already stored."""
        migrated = "deadline_weekday" not in data
        try:
            deadline_weekday = int(data["deadline_weekday"]) if not migrated else 4
        except (KeyError, TypeError, ValueError):
            deadline_weekday = 4
            migrated = True
        deadline_weekday = min(max(deadline_weekday, 0), 4)
        return cls(
            practice_id=str(data["practice_id"]),
            participant_emails=[str(e).strip().lower() for e in data.get("participant_emails") or []],
            deadline_weekday=deadline_weekday,
            summary_recipient=str(data.get("summary_recipient") or MELISSA_EMAIL).strip().lower(),
            active_from_week=str(data.get("active_from_week") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            schedule_version=SCHEDULE_V3,
            schedule_migrated=migrated,
            automation_enabled=bool(data.get("automation_enabled", False)),
            locked_through_week_ending=_locked_through_value(data.get("locked_through_week_ending")),
        )


@dataclass
class WeekState:
    practice_id: str
    week_ending: str
    locked_at: str = ""
    snapshot: list[dict[str, str]] = field(default_factory=list)
    summary_recipient: str = ""
    lock_deadline: str = ""
    schedule_version: int = SCHEDULE_V1

    def to_dict(self) -> dict[str, Any]:
        return {
            "practice_id": self.practice_id,
            "week_ending": self.week_ending,
            "locked_at": self.locked_at,
            "snapshot": [dict(row) for row in self.snapshot],
            "summary_recipient": self.summary_recipient,
            "lock_deadline": self.lock_deadline,
            "schedule_version": self.schedule_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WeekState":
        snapshot = []
        for row in data.get("snapshot") or []:
            if not isinstance(row, dict):
                continue
            snapshot.append(
                {
                    "email": str(row.get("email") or "").strip().lower(),
                    "display_name": str(row.get("display_name") or ""),
                    "clinician_id": str(row.get("clinician_id") or ""),
                }
            )
        return cls(
            practice_id=str(data["practice_id"]),
            week_ending=str(data["week_ending"]),
            locked_at=str(data.get("locked_at") or ""),
            snapshot=snapshot,
            summary_recipient=str(data.get("summary_recipient") or "").strip().lower(),
            lock_deadline=str(data.get("lock_deadline") or ""),
            schedule_version=int(data.get("schedule_version") or SCHEDULE_V1),
        )


@dataclass
class Submission:
    submission_id: str
    practice_id: str
    week_ending: str
    email: str
    display_name: str
    clinician_id: str
    lines: list[dict[str, Any]]
    created_at: str
    updated_at: str
    updated_by: str
    schedule_version: int = SCHEDULE_V1
    late: bool = False
    submitted_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "submission_id": self.submission_id,
            "practice_id": self.practice_id,
            "week_ending": self.week_ending,
            "email": self.email,
            "display_name": self.display_name,
            "clinician_id": self.clinician_id,
            "lines": [dict(line) for line in self.lines],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
            "schedule_version": self.schedule_version,
            "late": bool(self.late),
            "submitted_at": self.submitted_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Submission":
        return cls(
            submission_id=str(data["submission_id"]),
            practice_id=str(data["practice_id"]),
            week_ending=str(data["week_ending"]),
            email=str(data.get("email") or "").strip().lower(),
            display_name=str(data.get("display_name") or ""),
            clinician_id=str(data.get("clinician_id") or ""),
            lines=normalize_lines(list(data.get("lines") or [])),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            updated_by=str(data.get("updated_by") or ""),
            schedule_version=int(data.get("schedule_version") or SCHEDULE_V1),
            late=bool(data.get("late")),
            submitted_at=str(data.get("submitted_at") or ""),
        )


@dataclass
class Delivery:
    delivery_id: str
    practice_id: str
    week_ending: str
    kind: str
    recipient: str
    status: str
    claim_token: str = ""
    claimed_at: str = ""
    claim_expires_at: str = ""
    attempts: int = 0
    unlimited_retry: bool = False
    last_error: str = ""
    sent_at: str = ""
    updated_at: str = ""
    provider_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "practice_id": self.practice_id,
            "week_ending": self.week_ending,
            "kind": self.kind,
            "recipient": self.recipient,
            "status": self.status,
            "claim_token": self.claim_token,
            "claimed_at": self.claimed_at,
            "claim_expires_at": self.claim_expires_at,
            "attempts": self.attempts,
            "unlimited_retry": self.unlimited_retry,
            "last_error": self.last_error,
            "sent_at": self.sent_at,
            "updated_at": self.updated_at,
            "provider_id": self.provider_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Delivery":
        return cls(
            delivery_id=str(data["delivery_id"]),
            practice_id=str(data["practice_id"]),
            week_ending=str(data["week_ending"]),
            kind=str(data.get("kind") or ""),
            recipient=str(data.get("recipient") or "").strip().lower(),
            status=str(data.get("status") or "failed"),
            claim_token=str(data.get("claim_token") or ""),
            claimed_at=str(data.get("claimed_at") or ""),
            claim_expires_at=str(data.get("claim_expires_at") or ""),
            attempts=int(data.get("attempts") or 0),
            unlimited_retry=bool(data.get("unlimited_retry", False)),
            last_error=safe_error_code(str(data.get("last_error") or ""), fallback=""),
            sent_at=str(data.get("sent_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            provider_id=safe_provider_id(str(data.get("provider_id") or "")),
        )


@dataclass(frozen=True)
class ClaimedJob:
    delivery_id: str
    claim_token: str
    to: str
    subject: str
    body: str
    csv_filename: str = ""
    csv_text: str = ""
    practice_id: str = ""
    html: str = ""


@dataclass
class ClaimBatch:
    jobs: list[ClaimedJob]
    locked_weeks: int


def default_settings(practice_id: str, now: datetime) -> TimeSettings:
    moment = _iso(now)
    return TimeSettings(
        practice_id=practice_id,
        participant_emails=[],
        active_from_week=pay_week_ending(now).isoformat(),
        created_at=moment,
        updated_at=moment,
    )


class TimeStore:
    """Encrypted hours store.

    File mode reloads under an exclusive flock and writes via temp file +
    fsync + os.replace. That serializes processes on one machine (the Fly
    volume is a single writer). It is not a multi-host consensus lock.
    Memory mode uses a thread lock and is the test/dev default.
    """

    def __init__(self, *, mode: Optional[str] = None, path: Optional[os.PathLike[str] | str] = None) -> None:
        chosen = (mode if mode is not None else (os.environ.get(ENV_PERSIST) or "memory")).strip().lower()
        if chosen not in ("memory", "file"):
            raise RuntimeError(f"Unknown {ENV_PERSIST}={chosen!r}; use memory|file")
        self._mode = chosen
        raw_path = path if path is not None else (os.environ.get(ENV_PATH) or DEFAULT_PATH)
        self._path = Path(raw_path)
        self._thread_lock = threading.Lock()
        self._clear()

    def reset(self) -> None:
        with self.exclusive():
            self._clear()
            self._dirty = True
            self._flush_unlocked()

    def probe_readable(self) -> None:
        """Load the file if it exists. Do not create or replace it."""
        if self._mode != "file":
            return
        if not self._path.is_file():
            return
        with self.exclusive():
            return

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Serialize writers and flush dirty state even when the body raises.

        File mode reloads from disk after the lock is held so a peer process's
        commit is visible. A failed decrypt raises before any flush.
        """
        if self._mode != "file":
            with self._thread_lock:
                try:
                    yield
                finally:
                    self._flush_if_dirty()
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._path.with_name(self._path.name + ".lock")
        handle = open(lock_path, "a+")
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            self._load_from_disk()
            try:
                yield
            finally:
                self._flush_if_dirty()
        finally:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    def settings_view(self, user: User, now: Optional[datetime] = None) -> dict[str, Any]:
        self._require_manager(user)
        moment = now or utcnow()
        with self.exclusive():
            saved = self._settings.get(user.practice_id)
            settings = saved or default_settings(user.practice_id, moment)
            if saved is not None:
                self._apply_scope_locks(user.practice_id, saved, moment)
                self._flush_if_dirty()
            payload = self._settings_public(settings, moment, saved=saved is not None)
            payload["can_self_test"] = self._is_self_tester(user)
            return payload

    def save_settings(self, user: User, patch: dict[str, Any], now: Optional[datetime] = None) -> dict[str, Any]:
        self._require_manager(user)
        moment = now or utcnow()
        with self.exclusive():
            existing = self._settings.get(user.practice_id)
            # Lock under the previous schedule before applying edits, so a later
            # cutoff cannot reopen a week whose deadline already passed.
            if existing is not None:
                self._apply_scope_locks(user.practice_id, existing, moment)
            updated = self._merge_settings(user.practice_id, existing, patch, moment)
            self._settings[user.practice_id] = updated
            self._dirty = True
            self._apply_scope_locks(user.practice_id, updated, moment)
            self._flush_if_dirty()
            payload = self._settings_public(updated, moment, saved=True)
            payload["can_self_test"] = self._is_self_tester(user)
            return payload

    def me_view(self, user: User, now: Optional[datetime] = None, week: str = "") -> dict[str, Any]:
        moment = now or utcnow()
        email = _email(user.email)
        with self.exclusive():
            settings = self._settings.get(user.practice_id)
            if settings is not None:
                self._apply_scope_locks(user.practice_id, settings, moment)
                self._flush_if_dirty()
            effective = settings or default_settings(user.practice_id, moment)
            current = workweek_friday_for(moment)
            selected = _week_from_query(week) if (week or "").strip() else current
            state = self._get_week(user.practice_id, selected.isoformat())
            closed = week_closed_by_settings(selected, effective)
            approved = bool(state and state.locked_at)
            locked = approved or closed or not period_is_open(moment, selected, effective)
            entry = self._own_entry(user.practice_id, selected.isoformat(), email)
            history = self._history(user.practice_id, email)
            participant = bool(
                settings and any(row["email"] == email for row in self._active_participants(user.practice_id, settings))
            )
            edit_message = ""
            if closed:
                edit_message = CLOSED_WEEK_MESSAGE
            elif approved and not _hours_admin(user):
                edit_message = APPROVED_WEEK_MESSAGE
            return {
                "practice_id": user.practice_id,
                "email": email,
                "is_participant": participant,
                "can_manage_settings": can_manage_time(user),
                "can_view_payroll": can_view_payroll(user),
                "can_correct_locked": is_melissa(user),
                "can_self_test": self._is_self_tester(user),
                "can_edit": self._can_write(user, email, selected, moment, settings, state),
                "helper_text": HOURS_HELPER_TEXT,
                "pay_week_note": (
                    "This total is for the Monday–Friday shown below. "
                    "Saturday and Sunday after that Friday belong in it too."
                ),
                "hours_cap_note": HOURS_CAP_NOTE,
                "categories": [
                    {"id": key, "label": label} for key, label in KNOWN_CATEGORIES.items()
                ],
                "week": self._week_header(effective, selected, state),
                "viewing_current": selected == current,
                "entry": entry,
                "history": history,
                "locked": locked,
                "approved": approved,
                "edit_message": edit_message,
                "overdue_weeks": self._overdue_weeks(user.practice_id, email, effective, moment, participant),
                "open_weeks": self._open_past_weeks(user.practice_id, email, effective, moment, participant),
            }

    def save_hours(
        self,
        user: User,
        *,
        week_ending: str,
        hours: int,
        minutes: int,
        for_email: str = "",
        reason: str = "",
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        moment = now or utcnow()
        week = parse_week_ending(week_ending)
        raw = combine_hours_minutes(hours, minutes)
        lines = total_line(raw)
        target = _email(for_email) or _email(user.email)
        if not target:
            raise ValueError("An email is required to store hours.")
        with self.exclusive():
            settings = self._settings.get(user.practice_id)
            if week_closed_by_settings(week, settings):
                raise TimeAuthzError(CLOSED_WEEK_MESSAGE)
            if settings is not None:
                self._apply_scope_locks(user.practice_id, settings, moment)
                self._lock_if_due(user.practice_id, settings, week, moment)
            state = self._get_week(user.practice_id, week.isoformat())
            self._authorize_write(user, target, week, moment, settings, state)
            self._require_past_reason(user, target, week, moment, reason)
            display_name, clinician_id = self._identity(user, target, settings, state)
            key = self._sub_key(user.practice_id, week.isoformat(), target)
            existing_id = self._submission_index.get(key)
            past_deadline = bool(settings is not None and moment > deadline_instant(week, settings))
            late = bool(state and state.locked_at) or past_deadline
            if existing_id:
                sub = self._submissions[existing_id]
                before_lines = [dict(line) for line in sub.lines]
                before_minutes = line_minutes(before_lines)
                if before_minutes == raw:
                    self._flush_if_dirty()
                    return self._entry_public(sub)
                sub.lines = lines
                sub.display_name = display_name or sub.display_name
                sub.updated_at = _iso(moment)
                sub.updated_by = user.user_id
                sub.late = bool(sub.late or late)
                if not sub.submitted_at:
                    sub.submitted_at = sub.created_at or _iso(moment)
                self._append_audit(
                    sub,
                    user=user,
                    now=moment,
                    late=bool(sub.late),
                    before_lines=before_lines,
                    before_minutes=before_minutes,
                    reason=reason,
                )
            else:
                sub = Submission(
                    submission_id=str(uuid4()),
                    practice_id=user.practice_id,
                    week_ending=week.isoformat(),
                    email=target,
                    display_name=display_name or target,
                    clinician_id=clinician_id,
                    lines=lines,
                    created_at=_iso(moment),
                    updated_at=_iso(moment),
                    updated_by=user.user_id,
                    schedule_version=SCHEDULE_V2,
                    late=late,
                    submitted_at=_iso(moment),
                )
                self._submissions[sub.submission_id] = sub
                self._submission_index[key] = sub.submission_id
                self._append_audit(
                    sub,
                    user=user,
                    now=moment,
                    late=late,
                    before_lines=None,
                    before_minutes=None,
                    reason=reason,
                )
            self._dirty = True
            self._flush_if_dirty()
            return self._entry_public(sub)

    def patch_hours(
        self,
        user: User,
        submission_id: str,
        *,
        hours: int,
        minutes: int,
        reason: str = "",
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        moment = now or utcnow()
        with self.exclusive():
            sub = self._submissions.get(submission_id)
            if sub is None or sub.practice_id != user.practice_id:
                raise NotFoundError()
            return self._save_existing(user, sub, hours, minutes, moment, reason=reason)

    def week_view(
        self, user: User, week_ending: str, now: Optional[datetime] = None, version: Optional[int] = None
    ) -> dict[str, Any]:
        self._require_payroll_viewer(user)
        moment = now or utcnow()
        week = parse_week_ending(week_ending)
        with self.exclusive():
            self._quarantine_expired_claims(moment)
            settings = self._settings.get(user.practice_id)
            if settings is not None:
                self._apply_scope_locks(user.practice_id, settings, moment)
                self._lock_if_due(user.practice_id, settings, week, moment)
            report = self._report_unlocked(user.practice_id, week, moment, settings, version)
            closed = week_closed_by_settings(week, settings)
            report["can_correct"] = is_melissa(user) and not closed
            report["closed"] = closed
            if closed:
                report["locked"] = True
                report["lock_message"] = CLOSED_WEEK_MESSAGE
            self._flush_if_dirty()
            return report

    def recent_weeks(self, user: User, now: Optional[datetime] = None) -> dict[str, Any]:
        """Last eight Fridays plus the current one. Read only. Does not rewrite keys."""
        self._require_payroll_viewer(user)
        moment = now or utcnow()
        current = pay_week_ending(moment)
        fridays = [current - timedelta(days=7 * offset) for offset in range(0, 9)]
        with self.exclusive():
            settings = self._settings.get(user.practice_id)
            through = locked_through_day(settings)
            counts: dict[str, int] = {}
            for sub in self._submissions.values():
                if sub.practice_id != user.practice_id:
                    continue
                key = str(sub.week_ending)
                counts[key] = counts.get(key, 0) + 1
        return {
            "weeks": [
                {
                    "week_ending": friday.isoformat(),
                    "week_label": short_week_range(friday),
                    "submitted_count": counts.get(friday.isoformat(), 0),
                    "current": friday == current,
                    "locked": week_is_closed(friday, through),
                }
                for friday in fridays
            ]
        }

    def week_csv(self, user: User, week_ending: str, now: Optional[datetime] = None, version: Optional[int] = None) -> str:
        report = self.week_view(user, week_ending, now, version)
        return rows_to_csv(report["rows"])

    def preview_summary(self, user: User, week_ending: str, now: Optional[datetime] = None) -> dict[str, Any]:
        report = self.week_view(user, week_ending, now)
        subject, body, html, csv_text, filename = render_summary(report)
        return {
            "sent": False,
            "subject": subject,
            "body": body,
            "html": html,
            "csv": csv_text,
            "csv_filename": filename,
            "recipient": report["summary_recipient"],
            "rows": report["rows"],
            "missing": report["missing"],
        }

    def preview_reminder(
        self,
        user: User,
        *,
        slot: str,
        week_ending: str,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        self._require_manager(user)
        if slot not in ("first", "due", "heads_up", "overdue"):
            raise ValueError("slot must be first, due, heads_up, or overdue.")
        moment = now or utcnow()
        week = parse_week_ending(week_ending) if week_ending else pay_week_ending(moment)
        with self.exclusive():
            settings = self._settings.get(user.practice_id) or default_settings(user.practice_id, moment)
            if user.practice_id in self._settings:
                self._apply_scope_locks(user.practice_id, settings, moment)
                self._flush_if_dirty()
            report = self._report_unlocked(user.practice_id, week, moment, self._settings.get(user.practice_id))
            spec = _hours_spec(week, settings)
        messages = []
        for row in report["rows"]:
            if slot in ("due", "overdue") and row["status"] != "missing":
                continue
            name = str(row.get("display_name") or "")
            if slot == "overdue":
                subject, body, html = render_overdue(spec, name, spec.overdue_days[0])
            elif slot == "due":
                subject, body, html = render_due_today(spec, name)
            else:
                subject, body, html = render_heads_up(spec, name)
            messages.append({"to": row["email"], "subject": subject, "body": body, "html": html})
        return {"sent": False, "slot": slot, "messages": messages}

    def preview_hours_email(
        self,
        user: User,
        kind: str,
        *,
        sample: bool = True,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Render one hours email. Does not send and does not change settings."""
        self._require_manager(user)
        message = self._hours_test_message(user, kind, sample=sample, now=now or utcnow())
        return {
            "sent": False,
            "kind": kind,
            "sample": bool(sample),
            "to": message.to,
            "subject": message.subject,
            "body": message.text,
            "html": message.html,
        }

    def send_hours_email_test(
        self,
        user: User,
        kind: str,
        transport: Any,
        *,
        sample: bool = True,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Send one test copy to operations@ only. Does not claim a scheduled delivery."""
        self._require_manager(user)
        message = self._hours_test_message(user, kind, sample=sample, now=now or utcnow())
        if message.to != OPERATIONS_TEST_TO:
            raise TimeAuthzError("Hours test email can only be addressed to operations@heart4change.org.")
        result = transport(message)
        status = str(getattr(result, "status", "failed") or "failed")
        return {
            "sent": status == "sent",
            "status": status,
            "kind": kind,
            "sample": bool(sample),
            "to": message.to,
            "subject": message.subject,
            "last_error": "" if status == "sent" else safe_error_code(str(getattr(result, "detail", "") or "")),
        }

    def _hours_test_message(self, user: User, kind: str, *, sample: bool, now: datetime):
        from app.hr.time_mail import OutboundMail

        aliases = {"first": "heads_up", "due_day": "due"}
        kind = aliases.get(kind, kind)
        if kind not in ("heads_up", "due", "overdue", "summary"):
            raise ValueError("kind must be heads_up, due, overdue, or summary.")
        week = pay_week_ending(now)
        with self.exclusive():
            settings = self._settings.get(user.practice_id) or default_settings(user.practice_id, now)
            report = self._report_unlocked(user.practice_id, week, now, settings)
            spec = _hours_spec(week, settings)
        if sample:
            report = dict(report)
            report["rows"] = sample_rows()
            person = sample_reminder_person("due" if kind == "overdue" else kind)
        elif kind in ("due", "overdue"):
            person = next((row for row in report["rows"] if row["status"] == "missing"), None) or {}
        else:
            person = (report["rows"][:1] or [{}])[0]
        name = str(person.get("display_name") or "")
        if kind == "summary":
            subject, text, html = compose_summary(report)
        elif kind == "due":
            subject, text, html = render_due_today(spec, name)
        elif kind == "overdue":
            subject, text, html = render_overdue(spec, name, spec.overdue_days[0])
        else:
            subject, text, html = render_heads_up(spec, name)
        subject, text, html = as_test_copy(subject, text, html)
        return OutboundMail(
            to=OPERATIONS_TEST_TO,
            subject=subject,
            text=text,
            html=html,
            practice_id=user.practice_id,
        )

    def _is_self_tester(self, user: User) -> bool:
        """Enabled HR admin, own account only. Directory membership is not an admin grant."""
        if not can_manage_time(user):
            return False
        email = _email(user.email)
        settings = self._settings.get(user.practice_id)
        if not email or settings is None:
            return False
        return any(row["email"] == email for row in self._active_participants(user.practice_id, settings))

    def self_test_view(self, user: User, now: Optional[datetime] = None) -> dict[str, Any]:
        moment = now or utcnow()
        with self.exclusive():
            self._require_self_tester(user)
            return self._self_test_public(user, moment)

    def save_self_test_hours(
        self,
        user: User,
        *,
        hours: int,
        minutes: int,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Store hours on the self-test only. Ignores the payroll-week cutoff."""
        moment = now or utcnow()
        raw = combine_hours_minutes(hours, minutes)
        with self.exclusive():
            self._require_self_tester(user)
            email = _email(user.email)
            display_name, _clinician_id = self._name_for_email(user.practice_id, email)
            key = (user.practice_id, user.user_id)
            prior = self._self_tests.get(key) or {}
            self._self_tests[key] = {
                "practice_id": user.practice_id,
                "user_id": user.user_id,
                "email": email,
                "display_name": display_name or user.username or email,
                "lines": total_line(raw),
                "updated_at": _iso(moment),
                "label": "self_test",
                "sends": dict(prior.get("sends") or {}),
            }
            self._dirty = True
            payload = self._self_test_public(user, moment)
            self._flush_if_dirty()
            return payload

    def send_self_test(
        self,
        user: User,
        kind: str,
        transport: Any,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Send one labelled self-test message. A sent or uncertain result is not repeated."""
        if kind not in ("thursday", "friday", "summary"):
            raise ValueError("kind must be thursday, friday, or summary.")
        moment = now or utcnow()
        with self.exclusive():
            self._require_self_tester(user)
            message, blocked = self._prepare_self_test_send(user, kind, moment)
            if blocked is not None:
                return blocked
            assert message is not None
            token = str(uuid4())
            key = (user.practice_id, user.user_id)
            record = dict(self._self_tests.get(key) or {})
            sends = dict(record.get("sends") or {})
            sends[kind] = {
                "status": "sending",
                "claim_token": token,
                "claim_expires_at": _iso(moment + timedelta(seconds=120)),
                "to": message.to,
                "at": _iso(moment),
            }
            record["sends"] = sends
            record.setdefault("practice_id", user.practice_id)
            record.setdefault("user_id", user.user_id)
            record.setdefault("email", _email(user.email))
            record.setdefault("label", "self_test")
            self._self_tests[key] = record
            self._dirty = True
            self._flush_if_dirty()
        try:
            result = transport(message)
        except Exception as exc:
            # The sender reports an ambiguous network result itself. An
            # exception here means Gmail was not called.
            print("self_test_send_error", {"phase": "before_response", "type": type(exc).__name__}, flush=True)
            from app.hr.time_mail import MailResult

            result = MailResult(status="failed", detail="send_not_attempted")
        with self.exclusive():
            key = (user.practice_id, user.user_id)
            record = dict(self._self_tests.get(key) or {})
            sends = dict(record.get("sends") or {})
            slot = dict(sends.get(kind) or {})
            if slot.get("claim_token") != token or slot.get("status") != "sending":
                payload = self._self_test_public(user, moment)
                payload["send_result"] = {"kind": kind, "status": "stale", "duplicate": True}
                return payload
            status = getattr(result, "status", "uncertain")
            if status == "sent":
                slot["status"] = "sent"
                slot["sent_at"] = _iso(moment)
                slot["last_error"] = ""
                slot["gmail_message_id"] = safe_provider_id(str(getattr(result, "provider_id", "") or ""))
            elif status == "uncertain":
                slot["status"] = "uncertain"
                slot["last_error"] = safe_error_code(
                    str(getattr(result, "detail", "") or ""),
                    fallback="gmail_uncertain",
                )
            else:
                slot["status"] = "failed"
                slot["last_error"] = safe_error_code(str(getattr(result, "detail", "") or ""), fallback="mail_failed")
            slot["claim_token"] = ""
            sends[kind] = slot
            record["sends"] = sends
            self._self_tests[key] = record
            self._dirty = True
            payload = self._self_test_public(user, moment)
            payload["send_result"] = {
                "kind": kind,
                "status": slot["status"],
                "to": slot.get("to") or "",
                "duplicate": False,
                "last_error": slot.get("last_error") or "",
                "gmail_message_id": slot.get("gmail_message_id") or "",
            }
            self._flush_if_dirty()
            return payload

    def _prepare_self_test_send(
        self, user: User, kind: str, moment: datetime
    ) -> tuple[Optional[Any], Optional[dict[str, Any]]]:
        """Caller holds the lock. Returns a message, or a finished payload when not sending."""
        from app.hr.time_mail import OutboundMail

        key = (user.practice_id, user.user_id)
        record = dict(self._self_tests.get(key) or {})
        if _email(str(record.get("email") or user.email)) != _email(user.email) and record.get("email"):
            raise TimeAuthzError("Test weekly hours can only be sent for your own account.")
        sends = dict(record.get("sends") or {})
        prior = dict(sends.get(kind) or {})
        status = str(prior.get("status") or "")
        if status in ("sent", "uncertain"):
            payload = self._self_test_public(user, moment)
            payload["send_result"] = {
                "kind": kind,
                "status": status,
                "to": prior.get("to") or "",
                "duplicate": True,
                "last_error": prior.get("last_error") or "",
                "gmail_message_id": prior.get("gmail_message_id") or "",
            }
            return None, payload
        if status == "sending":
            expiry = str(prior.get("claim_expires_at") or "")
            if expiry and _parse_iso(expiry) > moment:
                raise TimeAuthzError("That test email is already being sent.")
            prior["status"] = "uncertain"
            prior["last_error"] = "claim_expired_unconfirmed"
            prior["claim_token"] = ""
            sends[kind] = prior
            record["sends"] = sends
            self._self_tests[key] = record
            self._dirty = True
            self._flush_if_dirty()
            payload = self._self_test_public(user, moment)
            payload["send_result"] = {"kind": kind, "status": "uncertain", "duplicate": True}
            return None, payload
        public = self._self_test_public(user, moment)
        if kind == "summary":
            summary = public.get("summary")
            if not summary:
                raise ValueError("Enter your test hours before sending the summary.")
            message = OutboundMail(
                to=str(summary["to"]),
                subject=str(summary["subject"]),
                text=str(summary["body"]),
                csv_filename=str(summary.get("csv_filename") or ""),
                csv_text=str(summary.get("csv") or ""),
            )
            if message.to != MELISSA_EMAIL:
                raise TimeAuthzError("The test summary can only be addressed to Melissa.")
        else:
            slot = public["thursday" if kind == "thursday" else "friday"]
            if slot["to"] != _email(user.email):
                raise TimeAuthzError("Thursday and Friday test emails go only to your own account.")
            message = OutboundMail(to=slot["to"], subject=slot["subject"], text=slot["body"])
        if not record.get("user_id"):
            record.update(
                {
                    "practice_id": user.practice_id,
                    "user_id": user.user_id,
                    "email": _email(user.email),
                    "display_name": public.get("display_name") or _email(user.email),
                    "label": "self_test",
                    "lines": list((public.get("entry") or {}).get("lines") or []),
                }
            )
            self._self_tests[key] = record
        return message, None

    def _require_self_tester(self, user: User) -> None:
        if not self._is_self_tester(user):
            raise TimeAuthzError(
                "Test weekly hours is only for an HR admin who is enabled for time entry, and only for their own account."
            )

    def _self_test_public(self, user: User, now: datetime) -> dict[str, Any]:
        email = _email(user.email)
        settings = self._settings.get(user.practice_id) or default_settings(user.practice_id, now)
        week = workweek_friday_for(now)
        state = self._get_week(user.practice_id, week.isoformat())
        header = self._week_header(settings, week, state)
        deadline = _parse_iso(header["deadline"])
        record = self._self_tests.get((user.practice_id, user.user_id))
        display_name = email
        lines: list[dict[str, Any]] = []
        if record and _email(str(record.get("email") or "")) == email:
            display_name = str(record.get("display_name") or email)
            lines = list(record.get("lines") or [])
        else:
            record = None
        thursday = _labelled_reminder(
            "first", week, deadline, settings.reminder_first_weekday, settings.reminder_first_time
        )
        friday = _labelled_reminder(
            "due", week, deadline, settings.reminder_due_weekday, settings.reminder_due_time
        )
        entry = None
        summary = None
        summary_note = "Enter your own hours in this test before the summary preview. Nothing is filled in for you."
        if lines:
            entry = self._entry_from_lines(
                practice_id=user.practice_id,
                week_ending=week.isoformat(),
                email=email,
                display_name=display_name,
                lines=lines,
                updated_at=str((record or {}).get("updated_at") or ""),
            )
            summary = _self_test_summary(entry, header)
            summary["delivery"] = _send_state((record or {}).get("sends", {}).get("summary") if record else None)
            summary_note = "Summary is addressed only to Melissa. Press Send to deliver this test once."
        from app.hr.gmail_oauth import connect_status

        mailbox = connect_status(user.practice_id)
        sender = str(mailbox.get("sender_email") or "")
        sends = dict((record or {}).get("sends") or {})
        thursday_state = _send_state(sends.get("thursday"))
        friday_state = _send_state(sends.get("friday"))
        summary_state = _send_state(sends.get("summary"))
        return {
            "label": "self_test",
            "sent": False,
            "banner": SELF_TEST_BANNER,
            "email": email,
            "display_name": display_name,
            "scheduled_mail": scheduled_mail_status(user.practice_id),
            "mailbox": mailbox,
            "sender": sender,
            "sender_note": str(mailbox.get("status_detail") or "")
            or (
                (
                    f"Verified sending mailbox: {sender}. {scheduled_mail_sentence(user.practice_id)}"
                    if sender
                    else "No sending mailbox is connected. "
                    + scheduled_mail_sentence(user.practice_id)
                    + " Connect a heart4change.org mailbox, then press Send."
                )
            ),
            "thursday": {
                "to": email,
                "subject": thursday[0],
                "body": thursday[1],
                "sent": thursday_state["status"] == "sent",
                "delivery": thursday_state,
            },
            "friday": {
                "to": email,
                "subject": friday[0],
                "body": friday[1],
                "sent": friday_state["status"] == "sent",
                "delivery": friday_state,
                "note": "Shown even if you already entered test hours. The real Friday reminder still goes only to people who have not submitted.",
            },
            "entry": entry,
            "summary": summary,
            "summary_note": summary_note,
            "summary_recipient": MELISSA_EMAIL,
            "week": header,
        }

    def _entry_from_lines(
        self,
        *,
        practice_id: str,
        week_ending: str,
        email: str,
        display_name: str,
        lines: list[dict[str, Any]],
        updated_at: str,
    ) -> dict[str, Any]:
        normalized = normalize_lines(lines)
        raw = line_minutes(normalized)
        rounded = round_payable_minutes(raw)
        hours, minutes = divmod(raw, 60)
        return {
            "submission_id": "",
            "practice_id": practice_id,
            "week_ending": week_ending,
            "email": email,
            "display_name": display_name,
            "hours": hours,
            "minutes": minutes,
            "raw_minutes": raw,
            "raw_display": clock_display(raw),
            "rounded_minutes": rounded,
            "rounded_display": clock_display(rounded),
            "decimal_hours": decimal_hours(rounded),
            "lines": normalized,
            "updated_at": updated_at,
            "label": "self_test",
        }

    def apply_due_locks(self, now: Optional[datetime] = None) -> int:
        moment = now or utcnow()
        with self.exclusive():
            count = 0
            for practice_id, settings in list(self._settings.items()):
                count += self._apply_scope_locks(practice_id, settings, moment)
            self._flush_if_dirty()
            return count

    def claim_due_jobs(
        self,
        now: datetime,
        *,
        lease: timedelta,
        backoff: tuple[timedelta, ...],
        max_attempts: int,
    ) -> ClaimBatch:
        with self.exclusive():
            self._quarantine_expired_claims(now)
            locked = 0
            jobs: list[ClaimedJob] = []
            for practice_id, settings in list(self._settings.items()):
                locked += self._apply_scope_locks(practice_id, settings, now)
                for week in _scope_weeks(settings, now):
                    jobs.extend(
                        self._claim_week(
                            practice_id,
                            settings,
                            week,
                            now,
                            lease=lease,
                            backoff=backoff,
                            max_attempts=max_attempts,
                        )
                    )
            self._flush_if_dirty()
            return ClaimBatch(jobs=jobs, locked_weeks=locked)

    def finish_delivery(
        self,
        delivery_id: str,
        claim_token: str,
        result: MailResult,
        now: datetime,
    ) -> str:
        with self.exclusive():
            outcome = self._finish_unlocked(delivery_id, claim_token, result, now)
            self._flush_if_dirty()
            return outcome

    # --- internals -----------------------------------------------------

    def _clear(self) -> None:
        self._settings: dict[str, TimeSettings] = {}
        self._weeks: dict[tuple[str, str, int], WeekState] = {}
        self._submissions: dict[str, Submission] = {}
        self._submission_index: dict[tuple[str, str, int, str], str] = {}
        self._audits: list[dict[str, Any]] = []
        self._deliveries: dict[str, Delivery] = {}
        self._delivery_index: dict[tuple[str, str, str, str], str] = {}
        self._directory: dict[str, dict[str, Any]] = {}
        self._self_tests: dict[tuple[str, str], dict[str, Any]] = {}
        self._dirty = False
        self._memory_blob: Optional[bytes] = None

    def _get_week(self, practice_id: str, week_ending: str, version: int = SCHEDULE_V2) -> Optional[WeekState]:
        return self._weeks.get((practice_id, week_ending, int(version)))

    def _put_week(self, state: WeekState) -> None:
        self._weeks[(state.practice_id, state.week_ending, int(state.schedule_version))] = state

    def _sub_key(
        self, practice_id: str, week_ending: str, email: str, version: int = SCHEDULE_V2
    ) -> tuple[str, str, int, str]:
        return (practice_id, week_ending, int(version), _email(email))

    def _require_manager(self, user: User) -> None:
        if not can_manage_time(user):
            raise TimeAuthzError(
                "Weekly hours settings are limited to an Admin."
            )

    def _require_payroll_viewer(self, user: User) -> None:
        if not can_view_payroll(user):
            raise TimeAuthzError("The payroll week is limited to Melissa and an Admin.")

    def _merge_settings(
        self,
        practice_id: str,
        existing: Optional[TimeSettings],
        patch: dict[str, Any],
        now: datetime,
    ) -> TimeSettings:
        base = existing or default_settings(practice_id, now)
        recipient = _require_email(str(patch.get("summary_recipient") or base.summary_recipient), field="summary recipient")
        emails = self._validate_participants(practice_id, list(patch.get("participant_emails") or []))
        deadline_weekday = _weekday(patch.get("deadline_weekday", base.deadline_weekday))
        if deadline_weekday > 4:
            raise ValueError("Deadline day must be Monday through Friday.")
        return TimeSettings(
            practice_id=practice_id,
            participant_emails=emails,
            deadline_weekday=deadline_weekday,
            summary_recipient=recipient,
            active_from_week=base.active_from_week or pay_week_ending(now).isoformat(),
            created_at=base.created_at or _iso(now),
            updated_at=_iso(now),
            schedule_version=SCHEDULE_V3,
            schedule_migrated=base.schedule_migrated,
            automation_enabled=bool(patch.get("automation_enabled", base.automation_enabled)),
            locked_through_week_ending=_locked_through_value(base.locked_through_week_ending),
        )

    def _validate_participants(self, practice_id: str, emails: list[str]) -> list[str]:
        existing = set()
        current = self._settings.get(practice_id)
        if current is not None:
            existing = set(current.participant_emails)
        directory = self._directory_emails(practice_id)
        roster: dict[str, int] = {}
        if directory is None:
            for clin in clinician_store.list_for_practice(practice_id):
                email = _email(clin.email)
                if email:
                    roster[email] = roster.get(email, 0) + 1
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in emails:
            email = _email(str(raw))
            if not email or email in seen:
                continue
            if email in existing:
                seen.add(email)
                cleaned.append(email)
                continue
            if directory is not None:
                if email not in directory:
                    raise ValueError(
                        f"{email} is not in the latest complete Google Workspace directory list."
                    )
            else:
                if email not in roster:
                    raise ValueError(
                        "Refresh Google Workspace before enabling someone who is not already saved. "
                        f"{email} is not an existing selection."
                    )
                if roster[email] > 1:
                    raise ValueError(f"The roster has more than one person with {email}.")
            seen.add(email)
            cleaned.append(email)
        return cleaned

    def _directory_emails(self, practice_id: str) -> Optional[set[str]]:
        snap = self._directory.get(practice_id) or {}
        if not snap.get("last_complete_at"):
            return None
        return {_email(str(row.get("email") or "")) for row in snap.get("users") or [] if _email(str(row.get("email") or ""))}

    def replace_directory_snapshot(
        self,
        practice_id: str,
        users: list[dict[str, str]],
        *,
        complete: bool = True,
    ) -> None:
        """Test and refresh helper. Does not change who is enabled."""
        deduped: list[dict[str, str]] = []
        seen: set[str] = set()
        for row in users:
            email = _email(str(row.get("email") or ""))
            if not email or email in seen:
                continue
            seen.add(email)
            deduped.append(
                {
                    "email": email,
                    "google_id": str(row.get("google_id") or ""),
                    "display_name": str(row.get("display_name") or email),
                }
            )
        deduped.sort(key=lambda item: (item["display_name"].casefold(), item["email"]))
        self._directory[practice_id] = {
            "practice_id": practice_id,
            "status": "ok" if complete else "error",
            "complete": complete,
            "last_complete_at": _iso(utcnow()) if complete else "",
            "last_attempt_at": _iso(utcnow()),
            "error_code": "" if complete else "directory_incomplete",
            "pages": 1,
            "listed": len(deduped),
            "skipped": {},
            "users": deduped,
        }
        self._dirty = True

    def _settings_public(self, settings: TimeSettings, now: datetime, *, saved: bool) -> dict[str, Any]:
        from app.hr.time_mail import delivery_flags

        week = workweek_friday_for(now)
        state = self._get_week(settings.practice_id, week.isoformat())
        return {
            "saved": saved,
            "practice_id": settings.practice_id,
            "participant_emails": list(settings.participant_emails),
            "deadline_weekday": settings.deadline_weekday,
            "schedule_preview": preview_sentence(
                schedule_for(collection_friday(now), settings.deadline_weekday),
                self._recipient_display_name(settings.practice_id, settings.summary_recipient),
            ),
            "summary_recipient": settings.summary_recipient,
            "corrector_email": MELISSA_EMAIL,
            "corrector_note": self._corrector_note(settings.practice_id),
            "active_from_week": settings.active_from_week,
            "timezone": "America/New_York",
            "schedule_note": SCHEDULE_NOTE,
            "schedule_warnings": [],
            "hours_cap_note": HOURS_CAP_NOTE,
            "helper_text": HOURS_HELPER_TEXT,
            "schedule_version": settings.schedule_version,
            "schedule_migrated": settings.schedule_migrated,
            "automation_enabled": settings.automation_enabled,
            "locked_through_week_ending": locked_through_day(settings).isoformat(),
            "locked_through_label": locked_through_sentence(locked_through_day(settings)),
            "scheduled_mail": (
                "on"
                if (os.environ.get("CRON_SECRET") or "").strip() and settings.automation_enabled
                else "off"
            ),
            "current_week": self._week_header(settings, week, state),
            "roster": self._staff_choices(settings.practice_id, set(settings.participant_emails)),
            "directory": self._directory_public(settings.practice_id),
            "delivery": delivery_flags(),
            "categories": [
                {"id": key, "label": label} for key, label in KNOWN_CATEGORIES.items()
            ],
        }

    def _apply_scope_locks(self, practice_id: str, settings: TimeSettings, now: datetime) -> int:
        count = 0
        for week in _scope_weeks(settings, now):
            if self._lock_if_due(practice_id, settings, week, now):
                count += 1
        return count

    def _lock_if_due(self, practice_id: str, settings: TimeSettings, week: date, now: datetime) -> bool:
        if week_closed_by_settings(week, settings) or week < FIRST_LIVE_WEEK_ENDING:
            return False
        existing = self._get_week(practice_id, week.isoformat(), SCHEDULE_V2)
        if existing and existing.locked_at:
            return False
        legacy = self._get_week(practice_id, week.isoformat(), SCHEDULE_V1)
        if legacy is not None:
            return False
        spec = _hours_spec(week, settings)
        if now <= spec.window_end:
            return False
        self._put_week(
            WeekState(
                practice_id=practice_id,
                week_ending=week.isoformat(),
                locked_at=_iso(now),
                snapshot=self._active_participants(practice_id, settings),
                summary_recipient=settings.summary_recipient,
                lock_deadline=spec.deadline_at.isoformat(),
                schedule_version=SCHEDULE_V2,
            )
        )
        self._dirty = True
        return True

    def _active_participants(self, practice_id: str, settings: TimeSettings) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        for email in settings.participant_emails:
            display_name, clinician_id = self._name_for_email(practice_id, email)
            rows.append(
                {
                    "email": email,
                    "display_name": display_name,
                    "clinician_id": clinician_id,
                }
            )
        rows.sort(key=lambda row: (row["display_name"].casefold(), row["email"]))
        return rows

    def _corrector_note(self, practice_id: str) -> str:
        name, _clinician_id = self._name_for_email(practice_id, MELISSA_EMAIL)
        if not name or name.strip().lower() == MELISSA_EMAIL:
            name = "Melissa Smith"
        return (
            f"After cutoff, only {name} can enter missing hours or correct entries. "
            f"{CORRECTOR_NOTE_TAIL}"
        )

    def _recipient_display_name(self, practice_id: str, email: str) -> str:
        name, _clinician_id = self._name_for_email(practice_id, email)
        if _email(email) == MELISSA_EMAIL and (not name or "@" in name or name.strip().lower() == _email(email)):
            return "Melissa Smith"
        return name

    def _name_for_email(self, practice_id: str, email: str) -> tuple[str, str]:
        for row in (self._directory.get(practice_id) or {}).get("users") or []:
            if _email(str(row.get("email") or "")) == email:
                return str(row.get("display_name") or email), str(row.get("google_id") or "")
        for clin in clinician_store.list_for_practice(practice_id):
            if _email(clin.email) == email:
                return clin.display_name, clin.clinician_id
        return email, ""

    def _staff_choices(self, practice_id: str, selected: set[str]) -> list[dict[str, Any]]:
        """Directory people, plus already-enabled emails the last complete list no longer has."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        snap = self._directory.get(practice_id) or {}
        if snap.get("last_complete_at"):
            for person in snap.get("users") or []:
                email = _email(str(person.get("email") or ""))
                if not email or email in seen:
                    continue
                seen.add(email)
                rows.append(
                    {
                        "email": email,
                        "display_name": str(person.get("display_name") or email),
                        "google_id": str(person.get("google_id") or ""),
                        "clinician_id": "",
                        "source": "directory",
                        "selectable": True,
                        "selected": email in selected,
                    }
                )
        else:
            for clin in clinician_store.list_for_practice(practice_id):
                email = _email(clin.email)
                if not email or email in seen:
                    continue
                seen.add(email)
                rows.append(
                    {
                        "email": email,
                        "display_name": clin.display_name,
                        "google_id": clin.google_id,
                        "clinician_id": clin.clinician_id,
                        "source": "roster_until_directory_refresh",
                        "selectable": True,
                        "selected": email in selected,
                    }
                )
        for email in sorted(selected):
            if email in seen:
                continue
            display_name, clinician_id = self._name_for_email(practice_id, email)
            rows.append(
                {
                    "email": email,
                    "display_name": display_name,
                    "google_id": "",
                    "clinician_id": clinician_id,
                    "source": "kept_selection",
                    "selectable": True,
                    "selected": True,
                }
            )
        rows.sort(key=lambda row: (row["display_name"].casefold(), row["email"]))
        return rows

    def _directory_public(self, practice_id: str) -> dict[str, Any]:
        from app.workspace_directory import DIRECTORY_SCOPE, directory_connection_status

        snap = self._directory.get(practice_id) or {}
        status = directory_connection_status(practice_id)
        return {
            "mode": status.get("mode") or "",
            "connected": bool(status.get("connected")),
            "domain": status.get("domain") or "",
            "scope": DIRECTORY_SCOPE,
            "connect_url": status.get("connect_url") or "",
            "status": str(snap.get("status") or "never"),
            "complete": bool(snap.get("complete")),
            "last_complete_at": str(snap.get("last_complete_at") or ""),
            "updated_label": directory_updated_label(str(snap.get("last_complete_at") or "")),
            "last_attempt_at": str(snap.get("last_attempt_at") or ""),
            "error_code": str(snap.get("error_code") or ""),
            "pages": int(snap.get("pages") or 0),
            "listed": int(snap.get("listed") or 0),
            "skipped": dict(snap.get("skipped") or {}),
            "note": (
                "The staff list is the last complete Google Workspace directory read for this practice domain. "
                "A failed refresh keeps that list and is marked incomplete. "
                "Being in the directory does not make someone an HR admin or enable time entry."
            ),
        }

    def refresh_directory(self, user: User, now: Optional[datetime] = None) -> dict[str, Any]:
        """Reload the selectable staff list. Does not enable anyone or change roles."""
        self._require_manager(user)
        moment = now or utcnow()
        from app.workspace_directory import WorkspaceDirectoryError, list_directory_fetch

        error_code = ""
        fetched = None
        try:
            fetched = list_directory_fetch(user.practice_id)
        except WorkspaceDirectoryError as exc:
            error_code = exc.code
        with self.exclusive():
            snap = dict(self._directory.get(user.practice_id) or {})
            snap.setdefault("users", [])
            snap["practice_id"] = user.practice_id
            snap["last_attempt_at"] = _iso(moment)
            if fetched is not None and fetched.complete:
                snap["users"] = [
                    {
                        "email": person.email,
                        "google_id": person.google_id,
                        "display_name": person.display_name,
                    }
                    for person in fetched.users
                ]
                snap["status"] = "ok"
                snap["complete"] = True
                snap["last_complete_at"] = _iso(moment)
                snap["error_code"] = ""
                snap["pages"] = fetched.pages
                snap["listed"] = len(fetched.users)
                snap["skipped"] = dict(fetched.skipped)
            else:
                snap["status"] = "error"
                snap["complete"] = False
                snap["error_code"] = error_code or (fetched.error_code if fetched else "directory_list_failed")
                if fetched is not None:
                    snap["pages"] = fetched.pages
                    snap["skipped"] = dict(fetched.skipped)
            self._directory[user.practice_id] = snap
            self._dirty = True
            settings = self._settings.get(user.practice_id) or default_settings(user.practice_id, moment)
            payload = self._settings_public(settings, moment, saved=user.practice_id in self._settings)
            payload["can_self_test"] = self._is_self_tester(user)
            self._flush_if_dirty()
            return payload

    def _people(self, practice_id: str, settings: Optional[TimeSettings], state: Optional[WeekState]) -> list[dict[str, str]]:
        if state and state.locked_at:
            return [dict(row) for row in state.snapshot]
        if settings is None:
            return []
        return self._active_participants(practice_id, settings)

    def _authorize_write(
        self,
        user: User,
        target: str,
        week: date,
        now: datetime,
        settings: Optional[TimeSettings],
        state: Optional[WeekState],
    ) -> None:
        if week_closed_by_settings(week, settings):
            raise TimeAuthzError(CLOSED_WEEK_MESSAGE)
        if not self._can_write(user, target, week, now, settings, state):
            own = target == _email(user.email)
            locked = bool(state and state.locked_at)
            if locked and _hours_admin(user):
                raise TimeAuthzError("That person is not on this locked week's roster.")
            if not own and not _hours_admin(user):
                if can_manage_time(user):
                    raise TimeAuthzError(
                        "Only the employee can edit before cutoff, and only Melissa can edit after cutoff."
                    )
                raise NotFoundError()
            if locked and not _hours_admin(user):
                raise TimeAuthzError(APPROVED_WEEK_MESSAGE)
            if not period_is_open(now, week, settings or default_settings(user.practice_id, now)):
                raise TimeAuthzError(
                    "This week is locked. Only Melissa can enter missing hours or corrections."
                )
            if not own:
                raise TimeAuthzError("Before cutoff, each person enters only their own hours.")
            raise TimeAuthzError("Only selected hourly staff can enter hours.")

    def _can_write(
        self,
        user: User,
        target: str,
        week: date,
        now: datetime,
        settings: Optional[TimeSettings],
        state: Optional[WeekState],
    ) -> bool:
        if week_closed_by_settings(week, settings):
            return False
        if not target or user.practice_id is None:
            return False
        own = target == _email(user.email)
        locked = bool(state and state.locked_at)
        if settings is None or not period_is_open(now, week, settings):
            if not (locked and state is not None and _may_correct_locked(user, target, own, week, now)):
                return False
        if locked:
            if state is None or not _may_correct_locked(user, target, own, week, now):
                return False
            return any(row["email"] == target for row in state.snapshot)
        people = self._active_participants(user.practice_id, settings)
        if own and any(row["email"] == target for row in people):
            return True
        on_roster = any(row["email"] == target for row in people)
        if is_melissa(user) and now > deadline_instant(week, settings) and on_roster:
            return True
        return bool(
            can_manage_time(user)
            and not own
            and week < workweek_friday_for(now)
            and on_roster
        )

    def _identity(
        self,
        user: User,
        target: str,
        settings: Optional[TimeSettings],
        state: Optional[WeekState],
    ) -> tuple[str, str]:
        for row in self._people(user.practice_id, settings, state):
            if row["email"] == target:
                return row["display_name"], row["clinician_id"]
        if target == _email(user.email):
            return user.username or target, ""
        return target, ""

    def _require_past_reason(self, user: User, target: str, week: date, moment: datetime, reason: str) -> None:
        if week < workweek_friday_for(moment) and target != _email(user.email) and not (reason or "").strip():
            raise ValueError("A reason is required to change a past week.")

    def _week_choice(self, friday: date, settings: TimeSettings) -> dict[str, str]:
        spec = _hours_spec(friday, settings)
        return {
            "week_ending": friday.isoformat(),
            "week_start": spec.week_start.isoformat(),
            "short_label": short_week_range(friday),
            "label": spec.label,
        }

    def _overdue_weeks(
        self,
        practice_id: str,
        email: str,
        settings: TimeSettings,
        moment: datetime,
        participant: bool,
    ) -> list[dict[str, str]]:
        """Past weeks that still send an overdue reminder for this person."""
        if not participant or not email:
            return []
        current = workweek_friday_for(moment)
        cursor = locked_through_day(settings) + timedelta(days=7)
        if cursor < FIRST_LIVE_WEEK_ENDING:
            cursor = FIRST_LIVE_WEEK_ENDING
        found: list[dict[str, str]] = []
        while cursor < current:
            if not week_closed_by_settings(cursor, settings):
                state = self._get_week(practice_id, cursor.isoformat())
                spec = _hours_spec(cursor, settings)
                missing = self._own_entry(practice_id, cursor.isoformat(), email) is None
                if missing and not (state and state.locked_at) and spec.deadline_at < moment <= spec.window_end:
                    found.append(self._week_choice(cursor, settings))
            cursor += timedelta(days=7)
        return found

    def _open_past_weeks(
        self,
        practice_id: str,
        email: str,
        settings: TimeSettings,
        moment: datetime,
        participant: bool,
    ) -> list[dict[str, Any]]:
        """Past weeks that are still open and not approved, submitted or not."""
        if not participant or not email:
            return []
        current = workweek_friday_for(moment)
        cursor = locked_through_day(settings) + timedelta(days=7)
        if cursor < FIRST_LIVE_WEEK_ENDING:
            cursor = FIRST_LIVE_WEEK_ENDING
        found: list[dict[str, Any]] = []
        while cursor < current:
            if not week_closed_by_settings(cursor, settings):
                state = self._get_week(practice_id, cursor.isoformat())
                if not (state and state.locked_at):
                    entry = self._own_entry(practice_id, cursor.isoformat(), email)
                    status = "missing" if entry is None else ("late" if entry.get("late") else "submitted")
                    row = self._week_choice(cursor, settings)
                    row["status"] = status
                    found.append(row)
            cursor += timedelta(days=7)
        return found

    def _save_existing(
        self,
        user: User,
        sub: Submission,
        hours: int,
        minutes: int,
        moment: datetime,
        reason: str = "",
    ) -> dict[str, Any]:
        """Caller holds the lock. ``sub`` is already practice-checked."""
        settings = self._settings.get(user.practice_id)
        week = parse_week_ending(sub.week_ending)
        if week_closed_by_settings(week, settings):
            raise TimeAuthzError(CLOSED_WEEK_MESSAGE)
        if settings is not None:
            self._apply_scope_locks(user.practice_id, settings, moment)
            self._lock_if_due(user.practice_id, settings, week, moment)
        state = self._get_week(user.practice_id, sub.week_ending, sub.schedule_version)
        self._authorize_write(user, sub.email, week, moment, settings, state)
        self._require_past_reason(user, sub.email, week, moment, reason)
        raw = combine_hours_minutes(hours, minutes)
        lines = total_line(raw)
        before_lines = [dict(line) for line in sub.lines]
        before_minutes = line_minutes(before_lines)
        if before_minutes != raw:
            display_name, clinician_id = self._identity(user, sub.email, settings, state)
            sub.lines = lines
            if display_name:
                sub.display_name = display_name
            if clinician_id:
                sub.clinician_id = clinician_id
            sub.updated_at = _iso(moment)
            sub.updated_by = user.user_id
            past_deadline = bool(settings is not None and moment > deadline_instant(week, settings))
            sub.late = bool(sub.late or state and state.locked_at or past_deadline)
            if not sub.submitted_at:
                sub.submitted_at = sub.created_at or _iso(moment)
            self._append_audit(
                sub,
                user=user,
                now=moment,
                late=bool(sub.late),
                before_lines=before_lines,
                before_minutes=before_minutes,
                reason=reason,
            )
            self._dirty = True
        self._flush_if_dirty()
        return self._entry_public(sub)

    def _append_audit(
        self,
        sub: Submission,
        *,
        user: User,
        now: datetime,
        late: bool,
        before_lines: Optional[list[dict[str, Any]]],
        before_minutes: Optional[int],
        reason: str = "",
    ) -> None:
        self._audits.append(
            {
                "audit_id": str(uuid4()),
                "practice_id": sub.practice_id,
                "week_ending": sub.week_ending,
                "submission_id": sub.submission_id,
                "employee_email": sub.email,
                "employee_name": sub.display_name,
                "actor_user_id": user.user_id,
                "actor_email": _email(user.email),
                "at": _iso(now),
                "late": late,
                "reason": (reason or "").strip()[:180],
                "before_minutes": before_minutes,
                "after_minutes": line_minutes(sub.lines),
                "before_lines": before_lines,
                "after_lines": [dict(line) for line in sub.lines],
            }
        )
        self._dirty = True

    def _own_entry(self, practice_id: str, week_ending: str, email: str) -> Optional[dict[str, Any]]:
        submission_id = self._submission_index.get(self._sub_key(practice_id, week_ending, email, SCHEDULE_V2))
        if not submission_id:
            return None
        return self._entry_public(self._submissions[submission_id])

    def _history(self, practice_id: str, email: str) -> list[dict[str, Any]]:
        rows = [
            self._entry_public(sub)
            for sub in self._submissions.values()
            if sub.practice_id == practice_id and sub.email == email
        ]
        rows.sort(key=lambda row: row["week_ending"], reverse=True)
        return rows

    def _entry_public(self, sub: Submission) -> dict[str, Any]:
        raw = line_minutes(sub.lines)
        rounded = round_payable_minutes(raw)
        hours, minutes = divmod(raw, 60)
        return {
            "submission_id": sub.submission_id,
            "practice_id": sub.practice_id,
            "week_ending": sub.week_ending,
            "week_label": _week_label(sub.week_ending),
            "email": sub.email,
            "display_name": sub.display_name,
            "hours": hours,
            "minutes": minutes,
            "raw_minutes": raw,
            "raw_display": clock_display(raw),
            "rounded_minutes": rounded,
            "rounded_display": clock_display(rounded),
            "decimal_hours": decimal_hours(rounded),
            "lines": [dict(line) for line in sub.lines],
            "updated_at": sub.updated_at,
            "submitted_at": sub.submitted_at or sub.created_at,
            "late": bool(sub.late),
        }

    def _week_header(self, settings: TimeSettings, week: date, state: Optional[WeekState]) -> dict[str, Any]:
        version = state.schedule_version if state is not None else SCHEDULE_V2
        if state and state.lock_deadline:
            deadline = _parse_iso(state.lock_deadline)
        else:
            deadline = deadline_instant(week, settings, version)
        if version == SCHEDULE_V1:
            start = week - timedelta(days=6)
            label = f"{_long_date(start)} – {_long_date(week)}"
            payroll = week
            coverage = week
            helper = "Historical Saturday–Friday payroll week. It is not relabeled as a Monday–Friday period."
        else:
            spec = _hours_spec(week, settings)
            start = spec.week_start
            label = spec.label
            historical = version < SCHEDULE_V3 and bool(state and state.locked_at)
            payroll = payroll_thursday(week) if historical else spec.summary_day
            if not historical:
                deadline = spec.deadline_at
            coverage = coverage_end(week)
            helper = HOURS_HELPER_TEXT
        submitted = 0
        missing = 0
        return {
            "week_ending": week.isoformat(),
            "schedule_version": version,
            "week_start": start.isoformat(),
            "label": label,
            "short_label": short_week_range(week),
            "payroll_date": payroll.isoformat(),
            "payroll_label": _long_date(payroll),
            "coverage_end": coverage.isoformat(),
            "coverage_note": helper,
            "deadline": deadline.isoformat(),
            "deadline_label": deadline_label(deadline),
            "closed": week_closed_by_settings(week, settings),
            "lock_message": CLOSED_WEEK_MESSAGE if week_closed_by_settings(week, settings) else "",
            "locked": bool(state and state.locked_at) or week_closed_by_settings(week, settings),
            "locked_at": state.locked_at if state else "",
            "dashboard_url": admin_url(week.isoformat(), version),
            "submitted_count": submitted,
            "missing_count": missing,
        }

    def _report_unlocked(
        self,
        practice_id: str,
        week: date,
        now: datetime,
        settings: Optional[TimeSettings],
        version: Optional[int] = None,
    ) -> dict[str, Any]:
        if version is None:
            if self._get_week(practice_id, week.isoformat(), SCHEDULE_V1) is not None and self._get_week(
                practice_id, week.isoformat(), SCHEDULE_V2
            ) is None:
                version = SCHEDULE_V1
            else:
                version = SCHEDULE_V2
        state = self._get_week(practice_id, week.isoformat(), int(version))
        effective = settings or default_settings(practice_id, now)
        people = self._people(practice_id, settings, state)
        rows: list[dict[str, Any]] = []
        for person in people:
            submission_id = self._submission_index.get(
                self._sub_key(practice_id, week.isoformat(), person["email"], version)
            )
            sub = self._submissions.get(submission_id) if submission_id else None
            if sub is None:
                rows.append(
                    {
                        "email": person["email"],
                        "display_name": person["display_name"],
                        "clinician_id": person.get("clinician_id") or "",
                        "status": "missing",
                        "submission_id": "",
                        "raw_minutes": None,
                        "raw_display": "",
                        "rounded_minutes": None,
                        "rounded_display": "",
                        "decimal_hours": "",
                        "lines": [],
                        "updated_at": "",
                    }
                )
                continue
            public = self._entry_public(sub)
            rows.append(
                {
                    "email": person["email"],
                    "display_name": person["display_name"] or public["display_name"],
                    "clinician_id": person.get("clinician_id") or sub.clinician_id,
                    "status": "late" if public.get("late") else "submitted",
                    "late": bool(public.get("late")),
                    "submitted_at": public.get("submitted_at") or "",
                    "submission_id": sub.submission_id,
                    "raw_minutes": public["raw_minutes"],
                    "raw_display": public["raw_display"],
                    "rounded_minutes": public["rounded_minutes"],
                    "rounded_display": public["rounded_display"],
                    "decimal_hours": public["decimal_hours"],
                    "lines": public["lines"],
                    "updated_at": public["updated_at"],
                }
            )
        rows.sort(key=lambda row: (row["display_name"].casefold(), row["email"]))
        header = self._week_header(effective, week, state)
        header["submitted_count"] = sum(1 for row in rows if row["status"] == "submitted")
        header["missing_count"] = sum(1 for row in rows if row["status"] == "missing")
        recipient = state.summary_recipient if state and state.locked_at else effective.summary_recipient
        recipient_name = self._recipient_display_name(practice_id, recipient)
        audits = [
            dict(row)
            for row in self._audits
            if row["practice_id"] == practice_id and row["week_ending"] == week.isoformat()
        ]
        audits.sort(key=lambda row: row["at"])
        notifications = [
            _delivery_public(item)
            for item in self._deliveries.values()
            if item.practice_id == practice_id and item.week_ending == week.isoformat()
        ]
        notifications.sort(key=lambda row: (row["kind"], row["recipient"]))
        return {
            **header,
            "practice_id": practice_id,
            "summary_recipient": recipient,
            "recipient_name": recipient_name,
            "rows": rows,
            "missing": [row["display_name"] for row in rows if row["status"] == "missing"],
            "audits": audits,
            "notifications": notifications,
        }

    def _claim_week(
        self,
        practice_id: str,
        settings: TimeSettings,
        week: date,
        now: datetime,
        *,
        lease: timedelta,
        backoff: tuple[timedelta, ...],
        max_attempts: int,
    ) -> list[ClaimedJob]:
        if week_closed_by_settings(week, settings):
            return []
        if week < FIRST_LIVE_WEEK_ENDING or not settings.automation_enabled:
            return []
        spec = _hours_spec(week, settings)
        state = self._get_week(practice_id, week.isoformat())
        locked = bool(state and state.locked_at)
        report = self._report_unlocked(practice_id, week, now, settings)
        jobs: list[ClaimedJob] = []
        keep: set[str] = set()

        def consider(kind: str, when: datetime, recipient: str, renderer: Any, *, create: bool) -> None:
            keep.add(kind)
            job = self._claim_mail(
                practice_id,
                week.isoformat(),
                kind,
                recipient,
                now,
                lease=lease,
                backoff=backoff,
                max_attempts=max_attempts,
                subject_body=renderer,
                allow_create=create and on_schedule_minute(now, when),
            )
            if job:
                jobs.append(job)

        if now >= spec.heads_up_at and not locked:
            for row in report["rows"]:
                if row["status"] != "missing":
                    continue
                consider(
                    "heads_up",
                    spec.heads_up_at,
                    row["email"],
                    lambda row=row: render_heads_up(spec, str(row.get("display_name") or "")),
                    create=True,
                )
        if now >= spec.due_at and not locked:
            for row in report["rows"]:
                if row["status"] != "missing":
                    continue
                consider(
                    "due_day",
                    spec.due_at,
                    row["email"],
                    lambda row=row: render_due_today(spec, str(row.get("display_name") or "")),
                    create=True,
                )
        if not locked:
            for day in spec.overdue_days:
                when = spec.overdue_at(day)
                if now < when:
                    continue
                for row in report["rows"]:
                    if row["status"] != "missing":
                        continue
                    consider(
                        f"overdue:{day.isoformat()}",
                        when,
                        row["email"],
                        lambda row=row, day=day: render_overdue(spec, str(row.get("display_name") or ""), day),
                        create=True,
                    )
        if report["rows"] and now >= spec.summary_at:
            subject, body, html, _csv_text, _filename = render_summary(report)
            consider(
                "summary",
                spec.summary_at,
                str(report["summary_recipient"]),
                lambda subject=subject, body=body, html=html: (subject, body, html),
                create=True,
            )
        self._cancel_obsolete(practice_id, week.isoformat(), keep, now)
        return jobs

    def _quarantine_expired_claims(self, now: datetime) -> None:
        """A claim whose lease expired never got a confirmed result.

        Resending would duplicate mail if Gmail had already accepted it, so
        the row becomes uncertain and stays visible for an operator.
        """
        for delivery in self._deliveries.values():
            if delivery.status != "claimed" or not delivery.claim_expires_at:
                continue
            if _parse_iso(delivery.claim_expires_at) > now:
                continue
            delivery.status = "uncertain"
            delivery.last_error = "claim_expired_unconfirmed"
            delivery.claim_token = ""
            delivery.unlimited_retry = False
            delivery.updated_at = _iso(now)
            self._dirty = True

    def automation_is_on(self, practice_id: str = "") -> bool:
        """Checkbox state already loaded. Does not take the store lock or send mail."""
        if practice_id:
            settings = self._settings.get(practice_id)
            return bool(settings and settings.automation_enabled)
        return any(item.automation_enabled for item in self._settings.values())

    def access_summary(self, user: User) -> dict[str, Any]:
        """Whether this user may enter hours. Does not enable anyone."""
        email = _email(user.email)
        with self.exclusive():
            self._quarantine_expired_claims(utcnow())
            self._flush_if_dirty()
            settings = self._settings.get(user.practice_id)
            selected = bool(
                settings
                and email
                and any(
                    row["email"] == email
                    for row in self._active_participants(user.practice_id, settings)
                )
            )
        return {
            "can_manage": can_manage_time(user),
            "can_view_payroll": can_view_payroll(user),
            "can_enter": selected,
            "can_correct_locked": is_melissa(user),
        }

    def _cancel_obsolete(self, practice_id: str, week_ending: str, keep: set[str], now: datetime) -> None:
        for delivery in list(self._deliveries.values()):
            if delivery.practice_id != practice_id or delivery.week_ending != week_ending:
                continue
            if delivery.kind in keep or delivery.status != "failed":
                continue
            delivery.status = "cancelled"
            delivery.claim_token = ""
            delivery.updated_at = _iso(now)
            self._dirty = True

    def _cancel_kind(self, practice_id: str, week_ending: str, kind: str, now: datetime) -> None:
        for delivery in list(self._deliveries.values()):
            if (
                delivery.practice_id == practice_id
                and delivery.week_ending == week_ending
                and delivery.kind == kind
                and delivery.status == "failed"
            ):
                delivery.status = "cancelled"
                delivery.claim_token = ""
                delivery.updated_at = _iso(now)
                self._dirty = True

    def _claim_mail(
        self,
        practice_id: str,
        week_ending: str,
        kind: str,
        recipient: str,
        now: datetime,
        *,
        lease: timedelta,
        backoff: tuple[timedelta, ...],
        max_attempts: int,
        subject_body: Any,
        csv_filename: str = "",
        csv_text: str = "",
        allow_create: bool = True,
    ) -> Optional[ClaimedJob]:
        recipient = _email(recipient)
        if not recipient:
            return None
        key = (practice_id, week_ending, kind, recipient)
        existing = self._deliveries.get(self._delivery_index.get(key, ""))
        if existing and existing.status in ("sent", "uncertain", "cancelled"):
            return None
        if existing and not _can_reclaim(existing, now, backoff, max_attempts):
            return None
        if existing is None and not allow_create:
            return None
        if existing is None:
            existing = Delivery(
                delivery_id=str(uuid4()),
                practice_id=practice_id,
                week_ending=week_ending,
                kind=kind,
                recipient=recipient,
                status="claimed",
            )
            self._deliveries[existing.delivery_id] = existing
            self._delivery_index[key] = existing.delivery_id
        existing.status = "claimed"
        existing.claim_token = str(uuid4())
        existing.claimed_at = _iso(now)
        existing.claim_expires_at = _iso(now + lease)
        existing.updated_at = _iso(now)
        self._dirty = True
        rendered = subject_body()
        subject, body = rendered[0], rendered[1]
        html = rendered[2] if len(rendered) > 2 else ""
        return ClaimedJob(
            delivery_id=existing.delivery_id,
            claim_token=existing.claim_token,
            to=recipient,
            subject=subject,
            body=body,
            csv_filename=csv_filename,
            csv_text=csv_text,
            practice_id=practice_id,
            html=html,
        )

    def _finish_unlocked(
        self,
        delivery_id: str,
        claim_token: str,
        result: MailResult,
        now: datetime,
    ) -> str:
        delivery = self._deliveries.get(delivery_id)
        if delivery is None or delivery.claim_token != claim_token or delivery.status != "claimed":
            return "stale"
        status = result.status
        if status == "sent":
            delivery.status = "sent"
            delivery.sent_at = _iso(now)
            delivery.last_error = ""
            delivery.provider_id = safe_provider_id(result.provider_id)
            delivery.unlimited_retry = False
        elif status == "uncertain":
            delivery.status = "uncertain"
            delivery.attempts += 1
            delivery.last_error = safe_error_code(result.detail, fallback="uncertain")
            delivery.unlimited_retry = False
        elif status == "not_ready":
            delivery.status = "failed"
            delivery.last_error = safe_error_code(result.detail, fallback="not_ready")
            delivery.unlimited_retry = True
        else:
            delivery.status = "failed"
            delivery.attempts += 1
            delivery.last_error = safe_error_code(result.detail, fallback="mail_failed")
            delivery.unlimited_retry = False
        delivery.claim_token = ""
        delivery.updated_at = _iso(now)
        self._dirty = True
        return status if status in ("sent", "uncertain", "not_ready") else "failed"

    def refresh_job(self, delivery_id: str, claim_token: str, now: datetime) -> Optional[ClaimedJob]:
        """Rebuild a claimed message under the lock immediately before send.

        A Friday reminder whose person submitted after the claim is cancelled
        instead of sent. A summary picks up hours saved after the claim.
        """
        with self.exclusive():
            delivery = self._deliveries.get(delivery_id)
            if delivery is None or delivery.claim_token != claim_token or delivery.status != "claimed":
                return None
            settings = self._settings.get(delivery.practice_id)
            if settings is None:
                return None
            week = parse_week_ending(delivery.week_ending)
            report = self._report_unlocked(delivery.practice_id, week, now, settings)
            spec = _hours_spec(week, settings)
            staff_kind = delivery.kind in ("heads_up", "due_day") or delivery.kind.startswith("overdue:")
            if staff_kind:
                row = next((item for item in report["rows"] if item["email"] == delivery.recipient), None)
                if row is None or row["status"] != "missing":
                    self._release_claim(delivery, now, status="cancelled")
                    return None
            if delivery.kind == "summary" and not report["rows"]:
                self._release_claim(delivery, now, status="cancelled")
                return None
            if delivery.kind == "summary":
                subject, body, html, csv_text, filename = render_summary(report)
                return ClaimedJob(
                    delivery_id=delivery.delivery_id,
                    claim_token=delivery.claim_token,
                    to=delivery.recipient,
                    subject=subject,
                    body=body,
                    csv_filename=filename,
                    csv_text=csv_text,
                    practice_id=delivery.practice_id,
                    html=html,
                )
            person = next((item for item in report["rows"] if item["email"] == delivery.recipient), None)
            name = str((person or {}).get("display_name") or "")
            if delivery.kind == "due_day":
                subject, body, html = render_due_today(spec, name)
            elif delivery.kind.startswith("overdue:"):
                subject, body, html = render_overdue(spec, name, date.fromisoformat(delivery.kind.split(":", 1)[1]))
            else:
                subject, body, html = render_heads_up(spec, name)
            return ClaimedJob(
                delivery_id=delivery.delivery_id,
                claim_token=delivery.claim_token,
                to=delivery.recipient,
                subject=subject,
                body=body,
                practice_id=delivery.practice_id,
                html=html,
            )

    def _release_claim(self, delivery: Delivery, now: datetime, *, status: str) -> None:
        delivery.status = status
        delivery.claim_token = ""
        delivery.updated_at = _iso(now)
        self._dirty = True

    def _load_from_disk(self) -> None:
        if not self._path.is_file():
            self._clear()
            return
        try:
            wrapper = json.loads(self._path.read_text(encoding="utf-8"))
            blob = base64.b64decode(str(wrapper.get("blob") or ""))
            payload = json.loads(decrypt_utf8(blob))
            if not isinstance(payload, dict):
                raise TimeStoreError()
        except TimeStoreError:
            raise
        except Exception as e:
            raise TimeStoreError() from e
        self._replace_payload(payload)

    def _replace_payload(self, payload: dict[str, Any]) -> None:
        self._clear()
        for item in payload.get("settings") or []:
            try:
                settings = TimeSettings.from_dict(item)
            except (KeyError, TypeError, ValueError):
                continue
            self._settings[settings.practice_id] = settings
        for item in payload.get("weeks") or []:
            try:
                week = WeekState.from_dict(item)
            except (KeyError, TypeError, ValueError):
                continue
            self._put_week(week)
        for item in payload.get("submissions") or []:
            try:
                sub = Submission.from_dict(item)
            except (KeyError, TypeError, ValueError):
                continue
            self._submissions[sub.submission_id] = sub
            self._submission_index[self._sub_key(sub.practice_id, sub.week_ending, sub.email, sub.schedule_version)] = sub.submission_id
        for item in payload.get("audits") or []:
            if isinstance(item, dict) and item.get("audit_id") and item.get("practice_id"):
                self._audits.append(dict(item))
        for item in payload.get("deliveries") or []:
            try:
                delivery = Delivery.from_dict(item)
            except (KeyError, TypeError, ValueError):
                continue
            self._deliveries[delivery.delivery_id] = delivery
            self._delivery_index[
                (delivery.practice_id, delivery.week_ending, delivery.kind, delivery.recipient)
            ] = delivery.delivery_id
        for item in payload.get("directory") or []:
            if isinstance(item, dict) and item.get("practice_id"):
                self._directory[str(item["practice_id"])] = dict(item)
        for item in payload.get("self_tests") or []:
            if not isinstance(item, dict):
                continue
            practice_id = str(item.get("practice_id") or "")
            user_id = str(item.get("user_id") or "")
            if practice_id and user_id:
                self._self_tests[(practice_id, user_id)] = dict(item)
        self._dirty = False

    def _dump(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "settings": [item.to_dict() for item in self._settings.values()],
            "weeks": [item.to_dict() for item in self._weeks.values()],
            "submissions": [item.to_dict() for item in self._submissions.values()],
            "audits": [dict(item) for item in self._audits],
            "deliveries": [item.to_dict() for item in self._deliveries.values()],
            "directory": [dict(item) for item in self._directory.values()],
            "self_tests": [dict(item) for item in self._self_tests.values()],
        }

    def _flush_unlocked(self) -> None:
        blob = encrypt_utf8(json.dumps(self._dump(), separators=(",", ":")))
        if self._mode == "file":
            wrapper = json.dumps(
                {"version": 1, "blob": base64.b64encode(blob).decode("ascii")},
                separators=(",", ":"),
            )
            _atomic_write(self._path, wrapper)
        else:
            self._memory_blob = blob
        self._dirty = False

    def _flush_if_dirty(self) -> None:
        if self._dirty:
            self._flush_unlocked()


def _delivery_public(delivery: Delivery) -> dict[str, Any]:
    exhausted = (
        delivery.status == "failed"
        and not delivery.unlimited_retry
        and delivery.attempts >= MAX_DELIVERY_ATTEMPTS
    )
    return {
        "delivery_id": delivery.delivery_id,
        "kind": delivery.kind,
        "recipient": delivery.recipient,
        "status": delivery.status,
        "attempts": delivery.attempts,
        "last_error": delivery.last_error,
        "sent_at": delivery.sent_at,
        "attempt_budget_exhausted": exhausted,
    }


def _on_schedule_minute(now: datetime, scheduled: datetime) -> bool:
    """True only for the scheduled minute. A later tick does not catch up."""
    return scheduled <= now < scheduled + timedelta(minutes=2)


def preview_new_sends(settings: TimeSettings, now: datetime, *, locked: bool = False) -> list[dict[str, str]]:
    """Sends a tick would create at ``now`` if none exist yet. Does not write or send."""
    planned: list[dict[str, str]] = []
    if not settings.automation_enabled:
        return planned
    for week in _scope_weeks(settings, now):
        spec = _hours_spec(week, settings)
        if not locked and on_schedule_minute(now, spec.heads_up_at):
            planned.append(
                {"week_ending": week.isoformat(), "kind": "heads_up", "at": spec.heads_up_at.isoformat(), "audience": "missing"}
            )
        if not locked and on_schedule_minute(now, spec.due_at):
            planned.append(
                {"week_ending": week.isoformat(), "kind": "due_day", "at": spec.due_at.isoformat(), "audience": "missing"}
            )
        if not locked:
            for day in spec.overdue_days:
                when = spec.overdue_at(day)
                if on_schedule_minute(now, when):
                    planned.append(
                        {
                            "week_ending": week.isoformat(),
                            "kind": f"overdue:{day.isoformat()}",
                            "at": when.isoformat(),
                            "audience": "missing",
                        }
                    )
        if on_schedule_minute(now, spec.summary_at):
            planned.append(
                {"week_ending": week.isoformat(), "kind": "summary", "at": spec.summary_at.isoformat(), "audience": "summary_recipient"}
            )
    return planned


def upcoming_slots(settings: TimeSettings, now: datetime) -> list[dict[str, str]]:
    """Scheduled minutes that have not already closed, including the open one."""
    slots: list[dict[str, str]] = []
    for week in _scope_weeks(settings, now):
        spec = _hours_spec(week, settings)
        candidates = [
            ("heads_up", spec.heads_up_at, "missing"),
            ("due_day", spec.due_at, "missing"),
            ("summary", spec.summary_at, "summary_recipient"),
        ]
        for day in spec.overdue_days:
            candidates.append((f"overdue:{day.isoformat()}", spec.overdue_at(day), "missing"))
        for kind, at, audience in candidates:
            if now < at + timedelta(minutes=2):
                slots.append(
                    {"week_ending": week.isoformat(), "kind": kind, "at": at.isoformat(), "audience": audience}
                )
    slots.sort(key=lambda row: row["at"])
    return slots


def _scope_weeks(settings: TimeSettings, now: datetime) -> list[date]:
    """Current collection week and the previous one, never before Nov 16–20, 2026."""
    current = pay_week_ending(now)
    previous = current - timedelta(days=7)
    weeks: list[date] = []
    for week in (previous, current):
        if week_closed_by_settings(week, settings) or week < FIRST_LIVE_WEEK_ENDING:
            continue
        spec = schedule_for(week, settings.deadline_weekday)
        if spec.heads_up_at - timedelta(days=1) <= now <= spec.window_end + timedelta(days=2):
            weeks.append(week)
    return weeks


def _can_reclaim(
    delivery: Delivery,
    now: datetime,
    backoff: tuple[timedelta, ...],
    max_attempts: int,
) -> bool:
    if delivery.status == "claimed":
        # Expired claims are quarantined instead of resent. The provider may
        # already have accepted the message.
        return False
    if delivery.status != "failed":
        return False
    last = _parse_iso(delivery.updated_at or delivery.claimed_at or _iso(now))
    if delivery.unlimited_retry:
        return now >= last + backoff[0]
    if delivery.attempts >= max_attempts:
        return False
    index = min(max(delivery.attempts - 1, 0), len(backoff) - 1)
    return now >= last + backoff[index]


def _send_state(slot: Optional[dict[str, Any]]) -> dict[str, Any]:
    status = str((slot or {}).get("status") or "")
    return {
        "status": status,
        "to": str((slot or {}).get("to") or ""),
        "at": str((slot or {}).get("sent_at") or (slot or {}).get("at") or ""),
        "last_error": str((slot or {}).get("last_error") or ""),
        "gmail_message_id": str((slot or {}).get("gmail_message_id") or ""),
        "can_send": status not in ("sent", "uncertain", "sending"),
    }


def _labelled_reminder(
    slot: str, week_ending: date, deadline: datetime, weekday: int, at_time: str
) -> tuple[str, str]:
    subject, body, _html = render_reminder(
        slot=slot, week_ending=week_ending, deadline=deadline, weekday=weekday, at_time=at_time
    )
    body = body.replace(TIME_ENTRY_URL, TIME_SELF_TEST_URL)
    return f"[TEST] {subject}", f"{SELF_TEST_BANNER}\n\n{body}"


def _self_test_summary(entry: dict[str, Any], header: dict[str, Any]) -> dict[str, Any]:
    subject = "[TEST] Weekly hours summary — self-test only"
    body = "\n".join(
        [
            SELF_TEST_BANNER,
            "",
            "Intended recipient when a send is approved later: " + MELISSA_EMAIL,
            "This is one person. It is not the practice payroll summary and it does not include anyone else.",
            "",
            f"Pay week shown for context: {header.get('label')}",
            f"Practice deadline shown for context: {header.get('deadline_label')}",
            "",
            f"- {entry['display_name']}: raw {entry['raw_display']}, payable {entry['rounded_display']} ({entry['decimal_hours']})",
            "",
            "Not sent.",
        ]
    )
    row = {
        "display_name": entry["display_name"],
        "email": entry["email"],
        "status": "submitted",
        "raw_minutes": entry["raw_minutes"],
        "rounded_minutes": entry["rounded_minutes"],
        "decimal_hours": entry["decimal_hours"],
    }
    return {
        "to": MELISSA_EMAIL,
        "subject": subject,
        "body": body,
        "csv": rows_to_csv([row]),
        "csv_filename": "weekly-hours-self-test.csv",
        "sent": False,
    }


def _mail_parts(
    spec: HoursSchedule,
    display_name: str,
    subject: str,
    note: str,
    link: str = TIME_ENTRY_URL,
) -> tuple[str, str, str]:
    return compose_reminder(
        week_label=spec.label,
        payroll_label=_long_date(spec.summary_day),
        deadline_label=deadline_label(spec.deadline_at),
        weekday_phrase=subject,
        coverage_note=note,
        display_name=display_name,
        link=link,
    )


def render_heads_up(spec: HoursSchedule, display_name: str) -> tuple[str, str, str]:
    heads = spec.heads_up_at.astimezone(ET).date()
    if (spec.deadline_on - heads).days == 1:
        subject = "Weekly hours are due tomorrow"
    else:
        subject = f"Weekly hours are due {_WEEKDAY_NAMES[spec.deadline_on.weekday()]}"
    return _mail_parts(
        spec,
        display_name,
        subject,
        "Enter the hours you already worked that Monday through Friday. "
        "If you worked the Saturday or Sunday after that Friday, include them here.",
    )


def render_due_today(spec: HoursSchedule, display_name: str) -> tuple[str, str, str]:
    return _mail_parts(
        spec,
        display_name,
        "Enter your weekly hours today",
        f"Hours are due today, {_long_date(spec.deadline_on)}, at 11:59 PM ET.",
    )


def render_overdue(spec: HoursSchedule, display_name: str, day: date) -> tuple[str, str, str]:
    _ = day
    return _mail_parts(
        spec,
        display_name,
        "Weekly hours are overdue",
        f"Your hours for {spec.label} were due {_long_date(spec.deadline_on)} and are now overdue.",
        link=staff_week_url(spec.week_ending),
    )


def render_reminder(
    *,
    slot: str,
    week_ending: date,
    deadline: datetime,
    weekday: int,
    at_time: str,
    display_name: str = "",
) -> tuple[str, str, str]:
    _ = slot
    weekend = coverage_end(week_ending)
    saturday = week_ending + timedelta(days=1)
    return compose_reminder(
        week_label=week_range_label(week_ending),
        payroll_label=_long_date(payroll_thursday(week_ending)),
        deadline_label=deadline_label(deadline),
        weekday_phrase=reminder_due_phrase(weekday, at_time),
        coverage_note=coverage_sentence(saturday, weekend),
        display_name=display_name,
        link=TIME_ENTRY_URL,
    )


def render_summary(report: dict[str, Any]) -> tuple[str, str, str, str, str]:
    link = str(
        report.get("dashboard_url")
        or admin_url(str(report["week_ending"]), int(report.get("schedule_version") or SCHEDULE_V2))
    )
    prepared = dict(report)
    prepared["dashboard_url"] = link
    subject, text, html = compose_summary(prepared)
    return subject, text, html, "", ""


def rows_to_csv(rows: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["employee", "email", "status", "raw_minutes", "rounded_minutes", "decimal_hours"]
    )
    for row in rows:
        if row["status"] == "missing":
            writer.writerow([_csv_cell(row["display_name"]), _csv_cell(row["email"]), "missing", "", "", ""])
        else:
            writer.writerow(
                [
                    _csv_cell(row["display_name"]),
                    _csv_cell(row["email"]),
                    row.get("status") or "submitted",
                    row["raw_minutes"],
                    row["rounded_minutes"],
                    row["decimal_hours"],
                ]
            )
    return buffer.getvalue()


def _csv_cell(value: str) -> str:
    text = str(value or "")
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _roster_options(practice_id: str, selected: set[str]) -> list[dict[str, Any]]:
    rows = []
    for clin in clinician_store.list_for_practice(practice_id):
        email = _email(clin.email)
        rows.append(
            {
                "clinician_id": clin.clinician_id,
                "display_name": clin.display_name,
                "email": email,
                "default_role": clin.default_role,
                "selectable": bool(email),
                "selected": bool(email) and email in selected,
            }
        )
    return rows


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _email(value: str) -> str:
    return (value or "").strip().lower()


def _require_email(value: str, *, field: str) -> str:
    email = _email(value)
    if not _EMAIL.fullmatch(email):
        raise ValueError(f"{field} must be one email address.")
    return email


def _weekday(value: Any) -> int:
    try:
        weekday = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError("weekday must be 0 (Monday) through 6 (Sunday).") from e
    if weekday < 0 or weekday > 6:
        raise ValueError("weekday must be 0 (Monday) through 6 (Sunday).")
    return weekday


def _require_friday(day: date) -> None:
    if day.weekday() != 4:
        raise ValueError("week_ending must be the Friday of a Saturday–Friday pay week.")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse_iso(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _long_date(day: date) -> str:
    return f"{day.strftime('%A, %B')} {day.day}, {day.year}"


def nav_for_user(user: User) -> dict[str, Any]:
    """Home-tile fields. Nobody is enabled until an admin selects them."""
    access = time_store.access_summary(user)
    if access["can_manage"]:
        return {
            "href": "/#time-settings",
            "status": "live",
            "description": "Choose who can enter hours.",
            "open_label": "Weekly hours settings",
        }
    if access.get("can_view_payroll"):
        return {
            "href": "/#time-admin",
            "status": "live",
            "description": "See this week's hours.",
            "open_label": "Payroll week",
        }
    if access["can_enter"]:
        return {
            "href": "/#time",
            "status": "live",
            "description": "Enter your weekly hours",
            "open_label": "Enter weekly hours",
        }
    return {
        "href": "",
        "status": "disabled",
        "description": "Hours entry isn't turned on for you yet.",
        "open_label": "",
    }


time_store = TimeStore()


def scheduled_mail_status(practice_id: str = "") -> str:
    """On only when the tick secret is set and the practice checkbox is on.

    ``TIME_MAIL_MODE`` is the retired service-account switch and is not consulted.
    """
    if not (os.environ.get("CRON_SECRET") or "").strip():
        return "off"
    return "on" if time_store.automation_is_on(practice_id) else "off"


def scheduled_mail_sentence(practice_id: str = "") -> str:
    if scheduled_mail_status(practice_id) == "on":
        return "Scheduled reminders and payroll links use this mailbox."
    return "Scheduled payroll mail stays off."
