"""Weekly hours: pay weeks, rounding, authz, cutoff, mail claim/retry."""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth import User, issue_token, user_store
from app.clinicians import clinician_store
from app.hr.time_entry import (
    HOURS_HELPER_TEXT,
    MAX_WEEK_MINUTES,
    MELISSA_EMAIL,
    REMINDER_DUE_SUBJECT,
    REMINDER_FIRST_SUBJECT,
    TIME_ENTRY_URL,
    TimeStore,
    TimeStoreError,
    combine_hours_minutes,
    deadline_instant,
    normalize_lines,
    pay_week_ending,
    round_payable_minutes,
    set_clock,
    time_store,
)
from app.hr.time_mail import (
    GmailSender,
    MailConfigError,
    MailResult,
    OutboundMail,
    RecordingMailer,
    load_service_account,
    set_mailer_for_tests,
)
from app.hr.time_schedule import run_tick
from app.main import app
from app.platform.catalog import CATALOG_ITEMS

WEEK = "2026-11-20"  # Monday Nov 16 – Friday Nov 20; due Friday 11:59 PM ET
WED = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)  # Wed Nov 18 10:00 EST
THU_0900 = datetime(2026, 11, 19, 14, 0, tzinfo=timezone.utc)  # Thu Nov 19 09:00 EST heads-up
FRI_0800 = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)  # Fri Nov 20 08:00 EST due-day reminder
FRI_1129 = datetime(2026, 11, 21, 4, 58, tzinfo=timezone.utc)  # Fri Nov 20 11:58 PM EST
FRI_1130 = datetime(2026, 11, 21, 4, 59, tzinfo=timezone.utc)  # Fri Nov 20 11:59 PM EST deadline
SUMMARY_AT = datetime(2026, 11, 23, 13, 0, tzinfo=timezone.utc)  # Mon Nov 23 08:00 EST summary
OVERDUE_AT = datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc)  # Mon Nov 23 09:00 EST first overdue


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(user)}"}


def _alice() -> dict[str, str]:
    _, user = user_store._users["alice"]
    return _auth(user)


def _named(user_id: str, name: str, practice: str, email: str) -> User:
    return User(user_id=user_id, username=name, practice_id=practice, email=email)


def _roster() -> None:
    jordan = clinician_store.get("practice-a", "clin-a-jordan")
    sam = clinician_store.get("practice-a", "clin-a-sam")
    dana = clinician_store.get("practice-a", "clin-a-dana")
    assert jordan and sam and dana
    jordan.email = "jordan@heart4change.org"
    jordan.display_name = "Jordan Lee"
    sam.email = "sam@heart4change.org"
    sam.display_name = "Sam Rivera"
    dana.email = "evan@heart4change.org"
    dana.display_name = "Evan Admin"
    dana.default_role = "admin"
    from app.access.store import access_store

    access_store.set_assignment("practice-a", "jordan@heart4change.org", "clinician")
    access_store.set_assignment("practice-a", "sam@heart4change.org", "clinician")


def _jordan() -> User:
    return _named("user-jordan", "Jordan Lee", "practice-a", "jordan@heart4change.org")


def _sam() -> User:
    return _named("user-sam", "Sam Rivera", "practice-a", "sam@heart4change.org")


def _evan() -> User:
    return _named("user-evan", "Evan Admin", "practice-a", "evan@heart4change.org")


def _melissa() -> User:
    return _named("user-melissa", "Melissa Smith", "practice-a", MELISSA_EMAIL)


def _settings(**overrides: object) -> dict:
    body: dict = {
        "participant_emails": ["jordan@heart4change.org", "sam@heart4change.org"],
        "reminder_first_weekday": 2,
        "reminder_first_time": "09:00",
        "reminder_due_weekday": 3,
        "reminder_due_time": "08:00",
        "summary_weekday": 3,
        "summary_time": "11:30",
        "summary_recipient": MELISSA_EMAIL,
        "automation_enabled": True,
    }
    body.update(overrides)
    return body


def _save_settings(client: TestClient, **overrides: object) -> dict:
    response = client.put("/hr/time/settings", headers=_alice(), json=_settings(**overrides))
    assert response.status_code == 200, response.text
    return response.json()


def _enter(client: TestClient, user: User, hours: int, minutes: int, *, week: str = WEEK, for_email: str = ""):
    return client.post(
        "/hr/time/entries",
        headers=_auth(user),
        json={"week_ending": week, "hours": hours, "minutes": minutes, "for_email": for_email},
    )


def _seed_existing_hours(week: str, email: str, name: str, minutes: int, submission_id: str = "sub-kept") -> str:
    """Put a row in the store the way an earlier save already did. Does not use the write API."""
    from app.hr.time_entry import SCHEDULE_V2, Submission, total_line

    sub = Submission(
        submission_id=submission_id,
        practice_id="practice-a",
        week_ending=week,
        email=email,
        display_name=name,
        clinician_id="clin-a-jordan",
        lines=total_line(minutes),
        created_at="2026-11-12T16:00:00+00:00",
        updated_at="2026-11-12T16:00:00+00:00",
        updated_by="user-jordan",
        schedule_version=SCHEDULE_V2,
    )
    with time_store.exclusive():
        time_store._submissions[sub.submission_id] = sub
        time_store._submission_index[time_store._sub_key("practice-a", week, email)] = sub.submission_id
    return sub.submission_id


@pytest.mark.parametrize(
    ("raw", "rounded", "decimal"),
    [
        (0, 0, "0.00"),
        (300, 300, "5.00"),  # 5:00
        (301, 315, "5.25"),  # 5:01
        (314, 315, "5.25"),  # 5:14
        (315, 315, "5.25"),  # 5:15 exact quarter
        (316, 330, "5.50"),  # 5:16
        (1, 15, "0.25"),
        (14, 15, "0.25"),
        (16, 30, "0.50"),
    ],
)
def test_round_up_to_next_quarter_hour(raw: int, rounded: int, decimal: str) -> None:
    from app.hr.time_entry import decimal_hours

    assert round_payable_minutes(raw) == rounded
    assert decimal_hours(rounded) == decimal


def test_hours_cap_is_the_minutes_in_a_week_not_eighty() -> None:
    assert combine_hours_minutes(80, 0) == 80 * 60
    assert combine_hours_minutes(80, 1) == 80 * 60 + 1
    assert combine_hours_minutes(168, 0) == MAX_WEEK_MINUTES
    with pytest.raises(ValueError):
        combine_hours_minutes(168, 1)
    with pytest.raises(ValueError):
        normalize_lines([{"category": "supervision", "minutes": 15}])


def test_history_and_recent_weeks_label_ranges_without_changing_keys(client: TestClient) -> None:
    from pathlib import Path

    from app.hr.hours_schedule import short_week_range

    assert short_week_range(date(2026, 11, 6)) == "Nov 2–6, 2026"
    assert short_week_range(date(2026, 12, 4)) == "Nov 30 – Dec 4, 2026"
    assert short_week_range(date(2026, 1, 2)) == "Dec 29, 2025 – Jan 2, 2026"
    _roster()
    set_clock(WED)
    _save_settings(client)
    _seed_existing_hours("2026-11-06", "jordan@heart4change.org", "Jordan Lee", 4 * 60 + 46)
    me = client.get("/hr/time/me", headers=_auth(_jordan())).json()
    body = me["history"][0]
    assert body["week_ending"] == "2026-11-06"
    assert body["week_label"] == "Nov 2–6, 2026"
    assert body["raw_minutes"] == 286
    me = client.get("/hr/time/me", headers=_auth(_jordan())).json()
    assert me["week"]["week_ending"] == "2026-11-20"
    assert me["week"]["short_label"] == "Nov 16–20, 2026"
    assert me["history"][0]["week_ending"] == "2026-11-06"
    assert me["history"][0]["week_label"] == "Nov 2–6, 2026"
    recent = client.get("/hr/time/weeks", headers=_alice())
    assert recent.status_code == 200, recent.text
    weeks = recent.json()["weeks"]
    assert [row["week_ending"] for row in weeks][:3] == ["2026-11-20", "2026-11-13", "2026-11-06"]
    assert len(weeks) == 9
    assert weeks[0]["current"] is True
    assert weeks[0]["week_label"] == "Nov 16–20, 2026"
    assert weeks[0]["submitted_count"] == 0
    older = next(row for row in weeks if row["week_ending"] == "2026-11-06")
    assert older["submitted_count"] == 1
    assert older["week_label"] == "Nov 2–6, 2026"
    assert older["locked"] is True
    assert weeks[0]["locked"] is False
    assert client.get("/hr/time/weeks", headers=_auth(_jordan())).status_code == 403
    page = Path("app/static/index.html").read_text(encoding="utf-8")
    assert "This week:" in page
    assert "time-admin-recent" in page
    assert "time-admin-range" in page
    assert "shortWeekRange" in page


def test_weeks_on_or_before_the_locked_through_friday_are_closed(client: TestClient) -> None:
    from pathlib import Path

    from app.hr.hours_schedule import CLOSED_WEEK_MESSAGE, locked_through_sentence
    from app.hr.time_entry import TimeSettings, _scope_weeks

    assert locked_through_sentence(date(2026, 11, 13)) == "Weeks through Nov 9–13, 2026 are locked."
    stored = {
        "practice_id": "practice-a",
        "participant_emails": ["jordan@heart4change.org"],
        "summary_recipient": MELISSA_EMAIL,
    }
    assert TimeSettings.from_dict(stored).locked_through_week_ending == "2026-11-13"
    kept = TimeSettings.from_dict({**stored, "locked_through_week_ending": "2026-11-20"})
    assert kept.locked_through_week_ending == "2026-11-20"
    assert TimeSettings.from_dict({**stored, "locked_through_week_ending": "2026-11-12"}).locked_through_week_ending == "2026-11-13"

    _roster()
    set_clock(WED)
    _save_settings(client, participant_emails=["jordan@heart4change.org"])
    hostile = _settings(participant_emails=["jordan@heart4change.org"])
    hostile["locked_through_week_ending"] = "2026-10-30"
    refused = client.put("/hr/time/settings", headers=_alice(), json=hostile)
    assert refused.status_code == 200, refused.text
    assert refused.json()["locked_through_week_ending"] == "2026-11-13"
    assert refused.json()["locked_through_label"] == "Weeks through Nov 9–13, 2026 are locked."

    submission_id = _seed_existing_hours("2026-11-06", "jordan@heart4change.org", "Jordan Lee", 286, "sub-nov6")
    audits_before = len(time_store._audits)
    for user, payload in (
        (_jordan(), {"week_ending": "2026-11-06", "hours": 1, "minutes": 0}),
        (_melissa(), {"week_ending": "2026-11-06", "hours": 9, "minutes": 0, "for_email": "jordan@heart4change.org"}),
        (_alice_user(), {"week_ending": "2026-11-13", "hours": 2, "minutes": 0, "for_email": "jordan@heart4change.org"}),
    ):
        blocked = client.post("/hr/time/entries", headers=_auth(user), json=payload)
        assert blocked.status_code == 403, blocked.text
        assert blocked.json()["detail"] == CLOSED_WEEK_MESSAGE
    patched = client.patch(
        f"/hr/time/entries/{submission_id}",
        headers=_auth(_melissa()),
        json={"hours": 8, "minutes": 0},
    )
    assert patched.status_code == 403, patched.text
    assert patched.json()["detail"] == CLOSED_WEEK_MESSAGE
    deleted = client.delete(f"/hr/time/entries/{submission_id}", headers=_auth(_alice_user()))
    assert deleted.status_code == 405
    assert time_store._submissions[submission_id].lines[0]["minutes"] == 286
    assert len(time_store._audits) == audits_before
    assert ("practice-a", "2026-11-06", 2) not in time_store._weeks

    week = client.get("/hr/time/week?week_ending=2026-11-06", headers=_alice())
    assert week.status_code == 200, week.text
    body = week.json()
    assert body["closed"] is True
    assert body["locked"] is True
    assert body["can_correct"] is False
    assert body["lock_message"] == CLOSED_WEEK_MESSAGE
    jordan = next(row for row in body["rows"] if row["email"] == "jordan@heart4change.org")
    assert jordan["status"] == "submitted"
    assert jordan["raw_minutes"] == 286
    assert ("practice-a", "2026-11-06", 2) not in time_store._weeks

    history = client.get("/hr/time/me", headers=_auth(_jordan())).json()
    assert history["history"][0]["week_ending"] == "2026-11-06"
    assert history["history"][0]["week_label"] == "Nov 2–6, 2026"
    assert history["history"][0]["raw_minutes"] == 286
    assert history["week"]["week_ending"] == "2026-11-20"
    assert history["week"]["closed"] is False
    assert history["can_edit"] is True

    recent = client.get("/hr/time/weeks", headers=_alice()).json()["weeks"]
    by_week = {row["week_ending"]: row for row in recent}
    assert by_week["2026-11-20"]["locked"] is False
    assert by_week["2026-11-13"]["locked"] is True
    assert by_week["2026-11-06"]["locked"] is True
    assert by_week["2026-11-06"]["submitted_count"] == 1

    set_clock(datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc))
    earlier = client.get("/hr/time/me", headers=_auth(_jordan())).json()
    assert earlier["week"]["week_ending"] == "2026-11-13"
    assert earlier["week"]["closed"] is True
    assert earlier["can_edit"] is False
    assert earlier["week"]["lock_message"] == CLOSED_WEEK_MESSAGE

    set_clock(THU_0900)
    settings = time_store._settings["practice-a"]
    assert date(2026, 11, 13) not in _scope_weeks(settings, THU_0900)
    assert time_store._claim_week(
        "practice-a",
        settings,
        date(2026, 11, 13),
        THU_0900,
        lease=timedelta(seconds=120),
        backoff=(timedelta(minutes=5),),
        max_attempts=3,
    ) == []
    settings.locked_through_week_ending = "2026-11-20"
    quiet = RecordingMailer()
    assert run_tick(mailer=quiet, now=THU_0900)["sent"] == 0
    assert quiet.sent == []
    settings.locked_through_week_ending = "2026-11-13"
    mailed = RecordingMailer()
    assert run_tick(mailer=mailed, now=THU_0900)["sent"] == 1
    assert mailed.sent[0].to == "jordan@heart4change.org"
    assert time_store._submissions[submission_id].lines[0]["minutes"] == 286

    assert "Leave next week for next week." in history["helper_text"]
    assert "Saturday and Sunday after that Friday belong in it too." in history["pay_week_note"]
    page = Path("app/static/index.html").read_text(encoding="utf-8")
    assert "Locked — this week is closed." in page
    assert "time-locked-through" in page
    assert 'id="time-locked-through"' in page


def test_same_week_is_due_friday_and_mail_skips_weekends() -> None:
    from app.hr.hours_schedule import preview_sentence, schedule_for
    from app.hr.time_entry import TimeSettings, coverage_end, pay_week_start

    thursday = datetime(2026, 11, 19, 14, 0, tzinfo=timezone.utc)  # 09:00 EST
    assert pay_week_ending(thursday).isoformat() == "2026-11-20"
    assert pay_week_start(pay_week_ending(thursday)).isoformat() == "2026-11-16"
    assert coverage_end(pay_week_ending(thursday)).isoformat() == "2026-11-22"
    weekend = datetime(2026, 11, 21, 15, 0, tzinfo=timezone.utc)  # Saturday
    assert pay_week_ending(weekend).isoformat() == "2026-11-20"
    monday = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
    assert pay_week_ending(monday).isoformat() == "2026-11-27"

    spec = schedule_for(date(2026, 11, 20), 4)
    assert spec.heads_up_at.isoformat().startswith("2026-11-19T09:00:00")
    assert spec.due_at.isoformat().startswith("2026-11-20T08:00:00")
    assert spec.deadline_at.isoformat().startswith("2026-11-20T23:59:00")
    assert spec.summary_at.isoformat().startswith("2026-11-23T08:00:00")
    assert spec.overdue_days[0].isoformat() == "2026-11-23"
    assert spec.overdue_days[0].weekday() == 0
    assert len(spec.overdue_days) == 10
    assert all(day.weekday() < 5 for day in spec.overdue_days)
    assert "Heads-up Thursday 9:00 AM" in preview_sentence(spec)
    assert "summary Monday 8:00 AM" in preview_sentence(spec)
    spring = deadline_instant(date(2026, 3, 20), TimeSettings(practice_id="p", participant_emails=[]))
    assert spring.astimezone(timezone.utc) == datetime(2026, 3, 21, 3, 59, tzinfo=timezone.utc)


def test_old_default_schedule_migrates_and_custom_times_stay(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    stored = {
        "practice_id": "practice-a",
        "participant_emails": ["jordan@heart4change.org"],
        "reminder_first_weekday": 3,
        "reminder_first_time": "09:00",
        "reminder_due_weekday": 4,
        "reminder_due_time": "08:00",
        "summary_weekday": 4,
        "summary_time": "11:30",
        "summary_recipient": MELISSA_EMAIL,
    }
    from app.hr.time_entry import TimeSettings

    migrated = TimeSettings.from_dict(stored)
    assert migrated.schedule_migrated is True
    assert migrated.deadline_weekday == 4
    assert migrated.participant_emails == ["jordan@heart4change.org"]
    assert migrated.summary_recipient == MELISSA_EMAIL
    assert migrated.automation_enabled is False
    kept = TimeSettings.from_dict({**stored, "deadline_weekday": 3, "automation_enabled": True})
    assert kept.schedule_migrated is False
    assert kept.deadline_weekday == 3
    assert kept.automation_enabled is True


def test_health_shows_scheduled_mail_only_when_the_checkbox_and_cron_are_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    health = client.get("/health").json()
    assert "scheduled_mail" not in health
    assert "time_mail_mode" not in health
    assert "cron_configured" not in health
    assert "phi_path" not in health
    monkeypatch.setenv("CRON_SECRET", "present-not-a-real-secret")
    armed = client.get("/health").json()
    assert "cron_configured" not in armed
    assert "present-not-a-real-secret" not in client.get("/health").text
    _roster()
    set_clock(WED)
    time_store.save_settings(_alice_user(), _settings(automation_enabled=True), WED)
    health = client.get("/health").json()
    assert "scheduled_mail" not in health
    view = time_store.settings_view(_alice_user(), WED)
    assert view["scheduled_mail"] == "on"
    assert view["automation_enabled"] is True
    assert "present-not-a-real-secret" not in client.get("/health").text


def test_november_payroll_does_not_backfill_and_thursday_goes_to_the_right_people() -> None:
    """Nothing for the Nov 9–13 week. The first live week is Nov 16–20."""
    from app.hr.time_entry import preview_new_sends, upcoming_slots

    _roster()
    old_week = datetime(2026, 11, 12, 13, 0, tzinfo=timezone.utc)  # Thu Nov 12 8:00 EST
    late_morning = datetime(2026, 11, 18, 15, 30, tzinfo=timezone.utc)  # Wed Nov 18 10:30 EST
    time_store.save_settings(
        _alice_user(),
        _settings(participant_emails=["jordan@heart4change.org"], automation_enabled=True),
        late_morning,
    )
    settings = time_store._settings["practice-a"]
    assert preview_new_sends(settings, old_week) == []
    assert run_tick(mailer=RecordingMailer(), now=old_week)["sent"] == 0
    assert preview_new_sends(settings, late_morning) == []
    upcoming = upcoming_slots(settings, late_morning)
    assert [row["kind"] for row in upcoming[:3]] == ["heads_up", "due_day", "summary"]
    assert upcoming[0]["at"].startswith("2026-11-19T09:00:00")
    assert upcoming[1]["at"].startswith("2026-11-20T08:00:00")
    assert upcoming[2]["at"].startswith("2026-11-23T08:00:00")
    mailer = RecordingMailer()
    assert run_tick(mailer=mailer, now=late_morning)["sent"] == 0

    due = run_tick(mailer=mailer, now=THU_0900)
    assert due["sent"] == 1
    assert [message.to for message in mailer.sent] == ["jordan@heart4change.org"]
    assert "were due" not in mailer.sent[0].text
    again = run_tick(mailer=mailer, now=THU_0900 + timedelta(seconds=30))
    assert again["sent"] == 0
    assert run_tick(mailer=mailer, now=THU_0900 + timedelta(hours=3))["sent"] == 0

    mailer.sent.clear()
    summary = run_tick(mailer=mailer, now=SUMMARY_AT)
    assert summary["sent"] == 1
    assert [message.to for message in mailer.sent] == [MELISSA_EMAIL]
    assert "week=2026-11-20" in mailer.sent[0].text
    repeat = run_tick(mailer=mailer, now=SUMMARY_AT + timedelta(seconds=20))
    assert repeat["sent"] == 0


def test_turning_automation_on_does_not_catch_up_a_passed_reminder() -> None:
    _roster()
    late = datetime(2026, 3, 18, 19, 0, tzinfo=timezone.utc)  # Wed 3:00 PM EDT
    time_store.save_settings(
        _alice_user(),
        _settings(participant_emails=["jordan@heart4change.org"], automation_enabled=True),
        late,
    )
    mailer = RecordingMailer()
    assert run_tick(mailer=mailer, now=late)["sent"] == 0
    assert mailer.sent == []


def test_legacy_week_is_not_relabeled(client: TestClient) -> None:
    from app.hr.time_entry import SCHEDULE_V1, WeekState

    _roster()
    set_clock(WED)
    _save_settings(client)
    time_store._put_week(
        WeekState(
            practice_id="practice-a",
            week_ending=WEEK,
            locked_at="2026-03-13T15:30:00+00:00",
            snapshot=[{"email": "jordan@heart4change.org", "display_name": "Jordan Lee", "clinician_id": ""}],
            summary_recipient=MELISSA_EMAIL,
            lock_deadline="2026-03-13T15:30:00+00:00",
            schedule_version=SCHEDULE_V1,
        )
    )
    legacy = client.get(f"/hr/time/week?week_ending={WEEK}&v=1", headers=_alice()).json()
    assert legacy["schedule_version"] == 1
    assert "Saturday" in legacy["label"]
    current = client.get(f"/hr/time/week?week_ending={WEEK}&v=2", headers=_alice()).json()
    assert current["schedule_version"] == 2
    assert current["label"].startswith("Monday, November 16, 2026")
    assert "Jordan Lee" in legacy["label"] or legacy["rows"][0]["display_name"] == "Jordan Lee"


def test_selected_staff_can_save_zero_and_history_stays_private(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client)
    saved = _enter(client, _jordan(), 0, 0)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["raw_minutes"] == 0
    assert body["rounded_minutes"] == 0
    assert body["decimal_hours"] == "0.00"
    assert body["lines"] == [{"category": "total", "minutes": 0}]

    denied = _enter(client, _evan(), 1, 0)
    assert denied.status_code == 403

    me = client.get("/hr/time/me", headers=_auth(_jordan()))
    assert me.status_code == 200
    assert HOURS_HELPER_TEXT in me.json()["helper_text"]
    assert me.json()["entry"]["raw_minutes"] == 0
    assert all(row["email"] == "jordan@heart4change.org" for row in me.json()["history"])

    sam = client.get("/hr/time/me", headers=_auth(_sam()))
    assert sam.json()["entry"] is None
    assert sam.json()["history"] == []

    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice())
    rows = {row["email"]: row for row in week.json()["rows"]}
    assert rows["jordan@heart4change.org"]["status"] == "submitted"
    assert rows["jordan@heart4change.org"]["raw_minutes"] == 0
    assert rows["sam@heart4change.org"]["status"] == "missing"
    assert rows["sam@heart4change.org"]["raw_minutes"] is None
    assert week.json()["missing"] == ["Sam Rivera"]


def test_pay_report_rounds_examples_and_csv_does_not_treat_missing_as_zero(client: TestClient) -> None:
    _roster()
    clinician_store.get("practice-a", "clin-a-sam").display_name = "=cmd"
    set_clock(WED)
    _save_settings(client)
    assert _enter(client, _jordan(), 5, 1).status_code == 200
    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    jordan = next(row for row in week["rows"] if row["email"] == "jordan@heart4change.org")
    assert (jordan["raw_minutes"], jordan["rounded_minutes"], jordan["decimal_hours"]) == (301, 315, "5.25")
    csv_text = client.get(f"/hr/time/week.csv?week_ending={WEEK}", headers=_alice()).text
    assert "Jordan Lee,jordan@heart4change.org,submitted,301,315,5.25" in csv_text
    assert "'=cmd,sam@heart4change.org,missing,,," in csv_text
    assert "missing,0,0,0.00" not in csv_text
    # Sorted by display name: '=cmd before Jordan because apostrophe is not part of sort.
    # Snapshot names are the roster names; '=cmd sorts before Jordan Lee.
    names = [row["display_name"] for row in week["rows"]]
    assert names == ["=cmd", "Jordan Lee"]


def test_server_locks_at_cutoff_without_a_tick_and_only_melissa_can_correct(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client)
    set_clock(FRI_1129)
    saved = _enter(client, _jordan(), 5, 0)
    assert saved.status_code == 200, saved.text
    submission_id = saved.json()["submission_id"]

    set_clock(FRI_1130)
    still_open = _enter(client, _jordan(), 5, 1)
    assert still_open.status_code == 200, still_open.text
    set_clock(datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc))
    late_self = _enter(client, _jordan(), 6, 0)
    assert late_self.status_code == 403
    assert late_self.json()["detail"] == "Approved, ask an admin to change it."

    needs_reason = client.patch(
        f"/hr/time/entries/{submission_id}",
        headers=_alice(),
        json={"hours": 9, "minutes": 0},
    )
    assert needs_reason.status_code == 422, needs_reason.text
    denied = client.patch(
        f"/hr/time/entries/{submission_id}",
        headers=_auth(_evan()),
        json={"hours": 9, "minutes": 0},
    )
    assert denied.status_code == 403, denied.text

    corrected = client.patch(
        f"/hr/time/entries/{submission_id}",
        headers=_auth(_melissa()),
        json={"hours": 5, "minutes": 16, "reason": "payroll correction"},
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["raw_minutes"] == 316
    assert corrected.json()["rounded_display"] == "5:30"
    assert corrected.json()["decimal_hours"] == "5.50"

    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    audit = week["audits"][-1]
    assert audit["late"] is True
    assert audit["actor_email"] == MELISSA_EMAIL
    assert audit["before_minutes"] == 301
    assert audit["after_minutes"] == 316
    assert audit["at"]
    assert audit["before_lines"] == [{"category": "total", "minutes": 301}]
    assert audit["after_lines"] == [{"category": "total", "minutes": 316}]
    # Earlier audit is unchanged.
    assert week["audits"][0]["after_minutes"] == 300

    missing = client.post(
        "/hr/time/entries",
        headers=_auth(_melissa()),
        json={"week_ending": WEEK, "hours": 1, "minutes": 0, "for_email": "sam@heart4change.org", "reason": "entered the missing week"},
    )
    assert missing.status_code == 200, missing.text
    filled = next(row for row in client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()["audits"] if row["employee_email"] == "sam@heart4change.org")
    assert filled["late"] is True
    assert filled["before_minutes"] is None
    assert filled["after_minutes"] == 60


def test_generic_admin_and_lookalike_cannot_edit_after_cutoff(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client)
    set_clock(FRI_1129)
    submission_id = _enter(client, _jordan(), 2, 0).json()["submission_id"]
    set_clock(FRI_1130)
    monkeypatch.setenv("ATTUNE_HR_ADMIN_EMAILS", "msmith@heart4change.com")
    lookalike = _named("user-lookalike", "Not Melissa", "practice-a", "msmith@heart4change.com")
    denied = client.patch(
        f"/hr/time/entries/{submission_id}",
        headers=_auth(lookalike),
        json={"hours": 3, "minutes": 0},
    )
    assert denied.status_code == 403
    untouched = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    jordan = next(row for row in untouched["rows"] if row["email"] == "jordan@heart4change.org")
    assert jordan["raw_minutes"] == 120


def test_settings_do_not_unlock_or_grant_correction_or_rewrite_the_locked_week(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client)
    set_clock(datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc))
    client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice())
    changed = _save_settings(
        client,
        participant_emails=["jordan@heart4change.org", "evan@heart4change.org"],
        summary_time="16:00",
        summary_recipient="evan@heart4change.org",
        reminder_first_time="09:07",
    )
    assert changed["corrector_email"] == MELISSA_EMAIL
    assert "does not change who may edit" in changed["corrector_note"]
    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    assert week["locked"] is True
    assert "11:59 PM ET" in week["deadline_label"]
    emails = [row["email"] for row in week["rows"]]
    assert emails == ["jordan@heart4change.org", "sam@heart4change.org"]
    denied = _enter(client, _evan(), 1, 0, for_email="jordan@heart4change.org")
    assert denied.status_code == 403
    allowed = client.post(
        "/hr/time/entries",
        headers=_auth(_melissa()),
        json={
            "week_ending": WEEK,
            "hours": 4,
            "minutes": 0,
            "for_email": "jordan@heart4change.org",
            "reason": "payroll correction",
        },
    )
    assert allowed.status_code == 200, allowed.text


def test_cross_practice_week_csv_and_entry_are_isolated(client: TestClient) -> None:
    _roster()
    riley = clinician_store.get("practice-b", "clin-b-riley")
    morgan = clinician_store.get("practice-b", "clin-b-morgan")
    assert riley and morgan
    riley.email = "riley@example.com"
    riley.display_name = "Riley Chen"
    morgan.email = "adminb@example.com"
    morgan.default_role = "admin"
    admin_b = _named("user-admin-b", "Admin B", "practice-b", "adminb@example.com")
    from app.access.store import access_store

    access_store.set_assignment("practice-b", "adminb@example.com", "admin")
    set_clock(WED)
    _save_settings(client)
    submission_id = _enter(client, _jordan(), 3, 0).json()["submission_id"]
    client.put(
        "/hr/time/settings",
        headers=_auth(admin_b),
        json=_settings(participant_emails=["riley@example.com"]),
    )
    other = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_auth(admin_b))
    assert other.status_code == 200, other.text
    assert [row["email"] for row in other.json()["rows"]] == ["riley@example.com"]
    csv_text = client.get(f"/hr/time/week.csv?week_ending={WEEK}", headers=_auth(admin_b)).text
    assert "Jordan" not in csv_text
    assert "riley@example.com" in csv_text
    missing = client.patch(
        f"/hr/time/entries/{submission_id}",
        headers=_auth(admin_b),
        json={"hours": 1, "minutes": 0},
    )
    assert missing.status_code == 404
    bob = user_store._users["bob"][1]
    assert client.get("/hr/time/week?week_ending=" + WEEK, headers=_auth(bob)).status_code == 403
    assert client.get("/hr/time/settings", headers=_auth(bob)).status_code == 403
    assert client.get("/hr/roster", headers=_auth(_melissa())).status_code == 403


def test_preview_and_test_reminder_never_send(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client)
    _enter(client, _jordan(), 5, 14)
    mailer = RecordingMailer()
    mailer.send = lambda message: (_ for _ in ()).throw(AssertionError("send"))  # type: ignore[method-assign]
    set_mailer_for_tests(mailer)
    preview = client.post(f"/hr/time/settings/preview?week_ending={WEEK}", headers=_alice())
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["sent"] is False
    assert "1 of 2 people have submitted hours" in body["body"]
    assert "1 still needs to submit." in body["body"]
    assert "Hi Melissa," in body["body"]
    assert f"https://clynotion.com/#time-admin?week={WEEK}&v=2" in body["body"]
    assert body["csv"] == ""
    assert "Monday, November 16, 2026" in body["body"]
    assert "Friday, November 20, 2026" in body["body"]
    reminder = client.post(
        "/hr/time/settings/test-reminder",
        headers=_alice(),
        json={"slot": "due", "week_ending": WEEK},
    )
    assert reminder.status_code == 200, reminder.text
    payload = reminder.json()
    assert payload["sent"] is False
    assert [item["to"] for item in payload["messages"]] == ["sam@heart4change.org"]
    assert payload["messages"][0]["subject"] == "Enter your weekly hours today"
    assert "now overdue" not in payload["messages"][0]["body"]
    assert TIME_ENTRY_URL in payload["messages"][0]["body"]
    assert "Monday, November 16, 2026" in payload["messages"][0]["body"]
    assert "Friday, November 20, 2026" in payload["messages"][0]["body"]
    assert "expect to work Friday" not in payload["messages"][0]["body"]
    first = client.post(
        "/hr/time/settings/test-reminder",
        headers=_alice(),
        json={"slot": "first", "week_ending": WEEK},
    ).json()
    assert {item["to"] for item in first["messages"]} == {
        "jordan@heart4change.org",
        "sam@heart4change.org",
    }
    assert first["messages"][0]["subject"] == "Weekly hours are due tomorrow"


def test_reminders_honor_exact_minutes_and_skip_submitted_including_zero(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client)
    _enter(client, _jordan(), 0, 0)
    mailer = RecordingMailer()
    set_mailer_for_tests(mailer)
    early = run_tick(mailer=mailer, now=THU_0900 - timedelta(minutes=2))
    assert early["sent"] == 0
    due = run_tick(mailer=mailer, now=THU_0900)
    assert due["sent"] == 1
    assert [message.to for message in mailer.sent] == ["sam@heart4change.org"]
    assert mailer.sent[0].subject == "Weekly hours are due tomorrow"
    assert TIME_ENTRY_URL in mailer.sent[0].text

    mailer.sent.clear()
    friday = run_tick(mailer=mailer, now=FRI_0800)
    assert friday["sent"] == 1
    assert mailer.sent[0].to == "sam@heart4change.org"
    assert mailer.sent[0].subject == "Enter your weekly hours today"
    again = run_tick(mailer=mailer, now=FRI_0800)
    assert again["sent"] == 0
    assert len(mailer.sent) == 1
    mailer.sent.clear()
    weekend = run_tick(mailer=mailer, now=datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc))
    assert weekend["sent"] == 0
    overdue = run_tick(mailer=mailer, now=OVERDUE_AT)
    assert overdue["sent"] == 1
    assert "now overdue" in mailer.sent[0].text
    assert "November 20, 2026" in mailer.sent[0].text
    mailer.sent.clear()
    tuesday = run_tick(mailer=mailer, now=datetime(2026, 11, 24, 14, 0, tzinfo=timezone.utc))
    assert tuesday["sent"] == 1
    mailer.sent.clear()
    _enter(client, _sam(), 1, 0)
    assert run_tick(mailer=mailer, now=datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc))["sent"] == 0


def test_summary_is_practice_isolated_and_melissa_edits_do_not_send_mail(client: TestClient) -> None:
    _roster()
    riley = clinician_store.get("practice-b", "clin-b-riley")
    morgan = clinician_store.get("practice-b", "clin-b-morgan")
    assert riley and morgan
    riley.email = "riley@example.com"
    riley.display_name = "Riley Chen"
    morgan.email = "adminb@example.com"
    morgan.default_role = "admin"
    admin_b = _named("user-admin-b", "Admin B", "practice-b", "adminb@example.com")
    from app.access.store import access_store

    access_store.set_assignment("practice-b", "adminb@example.com", "admin")
    set_clock(WED)
    _save_settings(client)
    time_store.save_settings(admin_b, _settings(participant_emails=["riley@example.com"]), WED)
    _enter(client, _jordan(), 5, 1)
    mailer = RecordingMailer()
    set_mailer_for_tests(mailer)
    result = run_tick(mailer=mailer, now=SUMMARY_AT)
    summaries = [message for message in mailer.sent if message.subject.startswith("Payroll hours are ready")]
    assert result["sent"] == 2
    assert len(summaries) == 2
    practice_a = next(message for message in summaries if "1 of 2 people have submitted" in message.text)
    practice_b = next(message for message in summaries if "0 of 1 people have submitted" in message.text)
    assert "Riley" not in practice_a.text
    assert "Jordan" not in practice_b.text
    assert f"week={WEEK}&v=2" in practice_a.text
    assert practice_a.csv_text == ""
    assert practice_b.csv_text == ""
    set_clock(SUMMARY_AT)
    before = len(mailer.sent)
    patched = client.patch(
        f"/hr/time/entries/{_submission_id(client)}",
        headers=_auth(_melissa()),
        json={"hours": 5, "minutes": 16, "reason": "payroll correction"},
    )
    assert patched.status_code == 200
    assert len(mailer.sent) == before


def _submission_id(client: TestClient) -> str:
    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    return next(row["submission_id"] for row in week["rows"] if row["email"] == "jordan@heart4change.org")


def test_parallel_ticks_claim_once_and_uncertain_is_not_retried() -> None:
    _roster()
    set_clock(THU_0900)
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), THU_0900)
    started = threading.Event()
    release = threading.Event()

    def slow(_message: OutboundMail) -> MailResult:
        started.set()
        assert release.wait(5)
        return MailResult(status="sent", detail="ok", provider_id="once")

    mailer = RecordingMailer(slow)
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            run_tick(mailer=mailer, now=THU_0900)
        except BaseException as exc:  # noqa: BLE001 — surfaced below
            errors.append(exc)

    first = threading.Thread(target=_run)
    second = threading.Thread(target=_run)
    first.start()
    assert started.wait(5)
    second.start()
    release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert len(mailer.sent) == 1

    uncertain = RecordingMailer(MailResult(status="uncertain", detail="gmail_uncertain"))
    time_store.reset()
    _roster()
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), THU_0900)
    assert run_tick(mailer=uncertain, now=THU_0900)["uncertain"] == 1
    assert run_tick(mailer=uncertain, now=THU_0900 + timedelta(hours=2))["sent"] == 0
    assert len(uncertain.sent) == 1


def _alice_user() -> User:
    return user_store._users["alice"][1]


def test_failed_sends_retry_with_backoff_then_stop_and_not_ready_does_not_burn_the_budget() -> None:
    _roster()
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), WED)
    calls = {"n": 0}

    def fail(_message: OutboundMail) -> MailResult:
        calls["n"] += 1
        return MailResult(status="failed", detail="gmail_http_500")

    mailer = RecordingMailer(fail)
    moment = THU_0900
    assert run_tick(mailer=mailer, now=moment)["failed"] == 1
    assert run_tick(mailer=mailer, now=moment + timedelta(minutes=6))["failed"] == 1
    assert run_tick(mailer=mailer, now=moment + timedelta(hours=1))["failed"] == 1
    stopped = run_tick(mailer=mailer, now=moment + timedelta(hours=3))
    assert stopped["sent"] == 0 and stopped["failed"] == 0
    assert calls["n"] == 3

    time_store.reset()
    _roster()
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), WED)
    calls["n"] = 0

    def not_ready(message: OutboundMail) -> MailResult:
        calls["n"] += 1
        if calls["n"] < 5:
            return MailResult(status="not_ready", detail="gmail_token_http_401")
        return MailResult(status="sent", detail="ok", provider_id="late")

    retry = RecordingMailer(not_ready)
    now = THU_0900
    for _ in range(4):
        run_tick(mailer=retry, now=now)
        now = now + timedelta(minutes=6)
    done = run_tick(mailer=retry, now=now)
    assert done["sent"] == 1
    assert calls["n"] == 5


def test_expired_claim_can_be_taken_and_a_stale_finish_does_not_overwrite_it() -> None:
    from app.hr.time_entry import _iso

    _roster()
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), WED)
    first = time_store.claim_due_jobs(
        THU_0900,
        lease=timedelta(seconds=120),
        backoff=(timedelta(minutes=5),),
        max_attempts=3,
    )
    assert len(first.jobs) == 1
    job = first.jobs[0]
    with time_store.exclusive():
        delivery = time_store._deliveries[job.delivery_id]
        delivery.claim_expires_at = _iso(THU_0900 - timedelta(minutes=1))
    second = time_store.claim_due_jobs(
        THU_0900,
        lease=timedelta(seconds=120),
        backoff=(timedelta(minutes=5),),
        max_attempts=3,
    )
    assert second.jobs == []
    assert time_store.finish_delivery(job.delivery_id, job.claim_token, MailResult("sent", "ok"), THU_0900) == "stale"
    delivery = next(iter(time_store._deliveries.values()))
    assert delivery.status == "uncertain"
    assert delivery.last_error == "claim_expired_unconfirmed"
    mailer = RecordingMailer()
    again = run_tick(mailer=mailer, now=THU_0900 + timedelta(hours=1))
    assert again["sent"] == 0
    assert mailer.sent == []
    week = time_store.week_view(_alice_user(), WEEK, THU_0900 + timedelta(hours=1))
    note = next(item for item in week["notifications"] if item["status"] == "uncertain")
    assert note["last_error"] == "claim_expired_unconfirmed"


def test_mailer_exception_is_uncertain_and_unconfigured_mail_does_not_consume_the_week() -> None:
    _roster()
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), WED)

    def explode(_message: OutboundMail) -> MailResult:
        raise RuntimeError("provider blew up")

    mailer = RecordingMailer(explode)
    assert run_tick(mailer=mailer, now=THU_0900)["uncertain"] == 1
    assert run_tick(mailer=mailer, now=THU_0900 + timedelta(hours=1))["claimed"] == 0

    time_store.reset()
    _roster()
    time_store.save_settings(_alice_user(), _settings(participant_emails=["jordan@heart4change.org"]), WED)
    blocked = RecordingMailer()
    blocked.set_ready("sa_missing")
    assert run_tick(mailer=blocked, now=THU_0900)["reason"] == "sa_missing"
    assert blocked.sent == []
    blocked.set_ready(None)
    assert run_tick(mailer=blocked, now=THU_0900)["sent"] == 1


def test_tick_endpoint_requires_the_secret_and_does_not_echo_it(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "cron-secret-do-not-echo"
    missing = client.post("/internal/time/tick")
    assert missing.status_code == 503
    assert secret not in missing.text
    monkeypatch.setenv("CRON_SECRET", secret)
    wrong = client.post("/internal/time/tick", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert secret not in wrong.text
    ok = client.post("/internal/time/tick", headers={"Authorization": f"Bearer {secret}"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["mail"] == "configured"
    assert ok.json()["sent"] == 0
    assert secret not in ok.text


def test_catalog_tile_is_live(client: TestClient) -> None:
    catalog = client.get("/catalog", headers=_alice()).json()
    hr = next(unit for unit in catalog if unit["id"] == "hr")
    tile = next(tool for tool in hr["tools"] if tool["id"] == "time_entry")
    assert tile["status"] == "live"
    assert tile["name"] == "Time Entry"
    assert tile["id"] == "time_entry"
    assert tile["href"] == "/#time-settings"
    assert tile["open_label"] == "Weekly hours settings"
    source = next(row for row in CATALOG_ITEMS if row["id"] == "time_entry")
    assert source["name"] == "Time Entry"
    assert source["description"] == "Enter your weekly hours"
    assert source["href"] == "/#time"


def test_sent_heads_up_is_not_claimed_again_after_reload(tmp_path) -> None:
    from app.hr.time_entry import DEFAULT_LEASE, DEFAULT_RETRY_BACKOFF, MAX_DELIVERY_ATTEMPTS

    _roster()
    path = tmp_path / "hr_time.enc"
    store = TimeStore(mode="file", path=path)
    store.save_settings(
        _alice_user(),
        _settings(participant_emails=["jordan@heart4change.org"], automation_enabled=True),
        THU_0900,
    )
    batch = store.claim_due_jobs(
        THU_0900,
        lease=DEFAULT_LEASE,
        backoff=DEFAULT_RETRY_BACKOFF,
        max_attempts=MAX_DELIVERY_ATTEMPTS,
    )
    assert [job.kind if hasattr(job, "kind") else job.to for job in batch.jobs]
    heads = [job for job in batch.jobs if job.to == "jordan@heart4change.org"]
    assert len(heads) == 1
    assert store.finish_delivery(
        heads[0].delivery_id,
        heads[0].claim_token,
        MailResult(status="sent", detail="ok", provider_id="heads-up"),
        THU_0900,
    ) == "sent"
    reloaded = TimeStore(mode="file", path=path)
    same_minute = reloaded.claim_due_jobs(
        THU_0900 + timedelta(seconds=30),
        lease=DEFAULT_LEASE,
        backoff=DEFAULT_RETRY_BACKOFF,
        max_attempts=MAX_DELIVERY_ATTEMPTS,
    )
    assert same_minute.jobs == []
    later = reloaded.claim_due_jobs(
        THU_0900 + timedelta(hours=3),
        lease=DEFAULT_LEASE,
        backoff=DEFAULT_RETRY_BACKOFF,
        max_attempts=MAX_DELIVERY_ATTEMPTS,
    )
    assert later.jobs == []


def test_encrypted_file_is_atomic_and_isolated_across_stores(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _roster()
    path = tmp_path / "hr_time.enc"
    store = TimeStore(mode="file", path=path)
    store.save_settings(_alice_user(), _settings(), WED)
    text = path.read_text(encoding="utf-8")
    assert "jordan@heart4change.org" not in text
    assert "Sam Rivera" not in text
    other = TimeStore(mode="file", path=path)
    loaded = other.settings_view(_alice_user(), WED)
    assert loaded["participant_emails"] == ["jordan@heart4change.org", "sam@heart4change.org"]

    original = path.read_text(encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr("app.hr.time_entry.os.replace", boom)
    with pytest.raises(OSError):
        store.save_settings(_alice_user(), _settings(summary_recipient="ops@heart4change.org"), WED)
    assert path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("*.tmp")) == []

    garbage = tmp_path / "bad.enc"
    garbage.write_text("not-a-secret-store", encoding="utf-8")
    broken = TimeStore(mode="file", path=garbage)
    with pytest.raises(TimeStoreError):
        broken.save_settings(_alice_user(), _settings(), WED)
    assert garbage.read_text(encoding="utf-8") == "not-a-secret-store"


def test_two_file_stores_serialize_concurrent_saves(tmp_path) -> None:
    _roster()
    path = tmp_path / "hours.enc"
    writer = TimeStore(mode="file", path=path)
    writer.save_settings(_alice_user(), _settings(), WED)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def save(hours: int, user: User) -> None:
        try:
            barrier.wait(5)
            store = TimeStore(mode="file", path=path)
            store.save_hours(user, week_ending=WEEK, hours=hours, minutes=0, now=WED)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=save, args=(4, _jordan())),
        threading.Thread(target=save, args=(6, _sam())),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert errors == []
    report = TimeStore(mode="file", path=path).week_view(_alice_user(), WEEK, WED)
    totals = {row["email"]: row["raw_minutes"] for row in report["rows"]}
    assert totals == {"jordan@heart4change.org": 240, "sam@heart4change.org": 360}


def test_service_account_errors_hide_the_secret_and_timeouts_are_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(MailConfigError) as exc:
        load_service_account("super-secret-key-material")
    assert exc.value.code == "sa_unreadable"
    assert "super-secret" not in str(exc.value)

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    sa = {"client_email": "hours-bot@example.iam.gserviceaccount.com", "private_key": pem, "token_uri": "https://oauth2.googleapis.com/token"}

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            assert "PRIVATE" not in request.content.decode()
            return httpx.Response(200, json={"access_token": "ya29.test-token", "expires_in": 3600})
        if "gmail.googleapis.com" in str(request.url):
            assert request.headers["authorization"] == "Bearer ya29.test-token"
            return httpx.Response(200, json={"id": "msg123"})
        return httpx.Response(500)

    monkeypatch.setenv("TIME_MAIL_SENDER", "operations@heart4change.org")
    sender = GmailSender(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        sa_loader=lambda: sa,
    )
    result = sender.send(OutboundMail(to="a@heart4change.org", subject="s", text="body"))
    assert result.status == "sent"
    assert result.provider_id == "msg123"
    assert "ya29" not in result.detail

    def timeout(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "ya29.test-token", "expires_in": 3600})
        raise httpx.ReadTimeout("timed out")

    slow = GmailSender(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(timeout)),
        sa_loader=lambda: sa,
    )
    uncertain = slow.send(OutboundMail(to="a@heart4change.org", subject="s", text="body"))
    assert uncertain.status == "uncertain"
    assert "ya29" not in uncertain.detail

    def refused(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "ya29.test-token", "expires_in": 3600})
        raise httpx.ConnectError("refused")

    down = GmailSender(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(refused)),
        sa_loader=lambda: sa,
    )
    failed = down.send(OutboundMail(to="a@heart4change.org", subject="s", text="body"))
    assert failed.status == "failed"
    assert failed.detail == "gmail_connect"


def test_nav_enables_only_selected_people(client: TestClient) -> None:
    _roster()
    bob = user_store._users["bob"][1]
    hidden = client.get("/catalog", headers=_auth(bob)).json()
    bob_tile = next(tool for unit in hidden if unit["id"] == "hr" for tool in unit["tools"] if tool["id"] == "time_entry")
    assert bob_tile["status"] == "disabled"
    assert bob_tile["href"] == ""
    home = client.get("/home", headers=_auth(bob)).json()
    assert all(tool["id"] != "time_entry" for tool in home["tools"])

    set_clock(WED)
    _save_settings(client, participant_emails=["jordan@heart4change.org"])
    jordan = client.get("/catalog", headers=_auth(_jordan())).json()
    jordan_tile = next(tool for unit in jordan if unit["id"] == "hr" for tool in unit["tools"] if tool["id"] == "time_entry")
    assert jordan_tile["href"] == "/#time"
    assert jordan_tile["status"] == "live"
    assert jordan_tile["name"] == "Time Entry"
    assert jordan_tile["description"] == "Enter your weekly hours"
    sam = client.get("/catalog", headers=_auth(_sam())).json()
    sam_tile = next(tool for unit in sam if unit["id"] == "hr" for tool in unit["tools"] if tool["id"] == "time_entry")
    assert sam_tile["status"] == "disabled"
    denied = _enter(client, _sam(), 1, 0)
    assert denied.status_code == 403
    melissa = client.get("/catalog", headers=_auth(_melissa())).json()
    melissa_tile = next(tool for unit in melissa if unit["id"] == "hr" for tool in unit["tools"] if tool["id"] == "time_entry")
    assert melissa_tile["href"] == "/#time-admin"


def test_directory_refresh_preserves_selection_and_does_not_grant_admin(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client, participant_emails=["jordan@heart4change.org"])
    saved = _enter(client, _jordan(), 4, 0)
    assert saved.status_code == 200, saved.text
    monkeypatch.setenv("ATTUNE_WORKSPACE_DIRECTORY", "mock")
    monkeypatch.setenv("GOOGLE_ALLOWED_DOMAINS", "example.com")
    refreshed = client.post("/hr/time/directory/refresh", headers=_alice())
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["directory"]["complete"] is True
    assert body["directory"]["status"] == "ok"
    assert "jordan@heart4change.org" in body["participant_emails"]
    selected = {row["email"] for row in body["roster"] if row["selected"]}
    assert selected == {"jordan@heart4change.org"}
    directory_emails = {row["email"] for row in body["roster"] if row["source"] == "directory"}
    assert "jamie.clinician@example.com" in directory_emails
    assert "jamie.clinician@example.com" not in selected
    again = client.post("/hr/time/directory/refresh", headers=_alice()).json()
    assert again["directory"]["listed"] == body["directory"]["listed"]
    assert again["participant_emails"] == body["participant_emails"]
    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    jordan = next(row for row in week["rows"] if row["email"] == "jordan@heart4change.org")
    assert jordan["raw_minutes"] == 240
    stranger = _named(
        "user-stranger",
        "Alex Supervisor",
        "practice-a",
        "alex.supervisor@example.com",
    )
    assert client.get("/hr/time/settings", headers=_auth(stranger)).status_code == 403


def test_self_test_is_isolated_from_payroll_and_ignores_cutoff(
    client: TestClient,
) -> None:
    from app.hr.time_mail import RecordingMailer, set_mailer_for_tests

    _roster()
    alice = user_store._users["alice"][1]
    dana = clinician_store.get("practice-a", "clin-a-dana")
    assert dana is not None
    dana.email = "alice@example.com"
    dana.display_name = "Alice Example"
    set_clock(WED)
    _save_settings(client, participant_emails=["alice@example.com", "jordan@heart4change.org"])
    mailer = RecordingMailer(lambda _message: (_ for _ in ()).throw(AssertionError("send")))
    set_mailer_for_tests(mailer)
    set_clock(datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc))
    blocked = _enter(client, alice, 1, 0)
    assert blocked.status_code == 403
    denied = client.get("/hr/time/self-test", headers=_auth(_jordan()))
    assert denied.status_code == 403
    bob = user_store._users["bob"][1]
    assert client.get("/hr/time/self-test", headers=_auth(bob)).status_code == 403
    preview = client.get("/hr/time/self-test", headers=_auth(alice))
    assert preview.status_code == 200, preview.text
    opened = preview.json()
    assert opened["sent"] is False
    assert opened["thursday"]["to"] == "alice@example.com"
    assert opened["thursday"]["subject"].startswith("[TEST] ")
    assert opened["friday"]["subject"].startswith("[TEST] ")
    assert opened["friday"]["to"] == "alice@example.com"
    assert opened["summary"] is None
    assert opened["summary_recipient"] == "msmith@heart4change.org"
    saved = client.put(
        "/hr/time/self-test",
        headers=_auth(alice),
        json={"hours": 5, "minutes": 1},
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["sent"] is False
    assert body["entry"]["raw_minutes"] == 301
    assert body["entry"]["decimal_hours"] == "5.25"
    assert body["friday"]["body"]
    assert body["summary"]["to"] == "msmith@heart4change.org"
    assert body["summary"]["sent"] is False
    assert "Alice Example" in body["summary"]["body"]
    assert "Jordan" not in body["summary"]["body"]
    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    emails = {row["email"]: row for row in week["rows"]}
    assert emails["alice@example.com"]["status"] == "missing"
    assert emails["alice@example.com"]["raw_minutes"] is None
    assert client.patch(
        "/hr/time/entries/does-not-exist",
        headers=_auth(alice),
        json={"hours": 2, "minutes": 0},
    ).status_code == 404


def test_open_week_uses_live_roster_until_cutoff(client: TestClient) -> None:
    _roster()
    set_clock(WED)
    _save_settings(client, participant_emails=["jordan@heart4change.org"])
    week = client.get(f"/hr/time/week?week_ending={WEEK}", headers=_alice()).json()
    assert [row["email"] for row in week["rows"]] == ["jordan@heart4change.org"]
    assert week["locked"] is False


def test_settings_copy_uses_names_dates_and_the_selected_reminder_time(client: TestClient) -> None:
    from pathlib import Path

    from app.hr.time_entry import directory_updated_label, reminder_due_phrase

    assert reminder_due_phrase(4, "23:59") == "Weekly hours are due by Friday at 11:59 PM."
    assert directory_updated_label("2026-11-06T19:00:00+00:00") == "Nov 6, 2026, 2:00 PM ET"
    assert "tomorrow" not in reminder_due_phrase(2, "09:00")
    assert "today" not in reminder_due_phrase(3, "08:00")

    _roster()
    set_clock(WED)
    time_store.replace_directory_snapshot(
        "practice-a",
        [
            {"email": "jordan@heart4change.org", "display_name": "Jordan Lee", "google_id": "jordan-1"},
            {"email": "sam@heart4change.org", "display_name": "Sam Rivera", "google_id": "sam-1"},
            {"email": MELISSA_EMAIL, "display_name": "Melissa Smith", "google_id": "melissa-1"},
        ],
    )
    time_store._directory["practice-a"]["last_complete_at"] = "2026-11-06T19:00:00+00:00"
    saved = _save_settings(client, deadline_weekday=4)
    assert saved["deadline_weekday"] == 4
    assert "Heads-up Thursday 9:00 AM" in saved["schedule_preview"]
    assert "summary Monday 8:00 AM" in saved["schedule_preview"]
    assert "10 business days" in saved["schedule_preview"]
    assert saved["corrector_note"].startswith("After cutoff, only Melissa Smith can")
    assert "msmith@" not in saved["corrector_note"]
    assert saved["directory"]["updated_label"] == "Nov 6, 2026, 2:00 PM ET"
    assert saved["participant_emails"] == ["jordan@heart4change.org", "sam@heart4change.org"]
    assert saved["schedule_warnings"] == []
    for stale in (
        "reminder_first_weekday",
        "reminder_first_time",
        "reminder_first_subject",
        "reminder_due_weekday",
        "reminder_due_time",
        "reminder_due_subject",
        "summary_weekday",
        "summary_time",
    ):
        assert stale not in saved
    assert "will not send" not in Path("app/static/index.html").read_text(encoding="utf-8")
    assert "time-settings-warnings" not in Path("app/static/index.html").read_text(encoding="utf-8")

    page = Path("app/static/index.html").read_text(encoding="utf-8")
    assert "Directory list updated on:" in page
    assert "Being listed does not enable hours" not in page
    assert "today!" not in page
    assert "Deadline day" in page
    assert "time-rem1-day" not in page
    assert "All times are Eastern." in page
    assert "Send scheduled reminders and payroll links" in page
    assert "the Thursday payroll link" not in page
    assert "A 15-minute poll" not in page
    assert "168:00 —" not in page
    assert "Weekly total cannot exceed 168:00" in Path("app/hr/time_entry.py").read_text(encoding="utf-8")


def test_hours_emails_group_the_week_and_keep_the_eastern_day() -> None:
    from app.hr.time_email import compose_reminder, compose_summary, eastern_day_label, sample_rows

    assert eastern_day_label("2026-11-19T04:30:00+00:00") == "November 18, 2026"
    assert eastern_day_label("2026-12-08") == "December 8, 2026"
    assert eastern_day_label("2026-12-08T00:00:00+00:00") == "December 8, 2026"
    report = {
        "label": "Monday, November 9, 2026 – Friday, November 13, 2026",
        "payroll_label": "Monday, November 23, 2026",
        "dashboard_url": "https://clynotion.com/#time-admin?week=2026-11-13&v=2",
        "recipient_name": "Melissa Smith",
        "rows": sample_rows(),
    }
    subject, text, html = compose_summary(report)
    assert "Monday, November 9, 2026" in subject
    assert "Friday, November 13, 2026" in subject
    assert "Hi Melissa," in text
    assert "1 of 2 people have submitted hours for Monday, November 9, 2026 – Friday, November 13, 2026." in text
    assert "1 still needs to submit." in text
    assert "Missing is not zero." not in text
    assert text.index("Riley Sample") < text.index("Not yet submitted") < text.index("Jordan Example")
    assert "32.50 hours" in text
    assert "submitted November 18, 2026" in text
    assert "Summary: Monday, November 23, 2026" in text
    assert "https://clynotion.com/#time-admin?week=2026-11-13&v=2" in text
    assert "https://clynotion.com/#time-admin?week=2026-11-13&amp;v=2" in html
    assert "2026-11-20" not in text
    assert "2026-11-20" not in html
    assert "Review hours" in html
    assert "#0f6e56" in html
    everyone = dict(report)
    everyone["rows"] = [row for row in sample_rows() if row["status"] == "submitted"]
    everyone["rows"].append(dict(sample_rows()[1], status="submitted", decimal_hours="10.00", updated_at="2026-11-13T16:00:00+00:00"))
    _subject, all_text, _html = compose_summary(everyone)
    assert "Everyone has submitted hours for Monday, November 9, 2026 – Friday, November 13, 2026." in all_text
    reminder_subject, reminder_text, reminder_html = compose_reminder(
        week_label=report["label"],
        payroll_label=report["payroll_label"],
        deadline_label="Friday, November 20, 2026 at 11:59 PM ET",
        weekday_phrase="Weekly hours are due by Wednesday at 9:00 AM.",
        coverage_note="Enter the hours you already worked that Monday through Friday.",
        display_name="Riley Sample",
        link=TIME_ENTRY_URL,
    )
    assert reminder_subject == "Weekly hours are due by Wednesday at 9:00 AM."
    assert "Hi Riley," in reminder_text
    assert "already worked" in reminder_text
    assert "Summary: Monday, November 23, 2026" in reminder_text
    assert TIME_ENTRY_URL in reminder_text
    assert TIME_ENTRY_URL in reminder_html
    assert "Enter hours" in reminder_html
    assert "Monday, November 9, 2026" in reminder_html


def test_hours_email_test_sends_only_to_operations_and_can_use_sample_names(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from app.hr.time_email import OPERATIONS_TEST_TO

    _roster()
    set_clock(WED)
    before = _save_settings(client)
    captured: list[OutboundMail] = []

    def fake_send(_practice_id: str, message: OutboundMail) -> MailResult:
        captured.append(message)
        return MailResult(status="sent", detail="ok", provider_id="hours-test")

    monkeypatch.setattr("app.hr.gmail_oauth.deliver_self_test_message", fake_send)
    preview = client.post(
        "/hr/time/settings/email-test/preview",
        headers=_alice(),
        json={"kind": "summary", "sample": True},
    )
    assert preview.status_code == 200, preview.text
    shown = preview.json()
    assert shown["sent"] is False
    assert shown["to"] == OPERATIONS_TEST_TO
    assert shown["subject"].startswith("[TEST] Payroll hours are ready")
    assert "Riley Sample" in shown["body"]
    assert "Jordan Example" in shown["body"]
    assert "Jordan Lee" not in shown["body"]
    assert "1 of 2 people have submitted hours" in shown["html"]
    assert "Hi Melissa," in shown["html"]
    assert "Monday, November 16, 2026" in shown["html"]
    assert "week=2026-11-20" in shown["html"]
    assert "week=2026-11-20" in shown["html"]
    assert "November 18, 2026" in shown["html"]
    assert captured == []
    sent = client.post(
        "/hr/time/settings/email-test/send",
        headers=_alice(),
        json={"kind": "summary", "sample": True},
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["to"] == OPERATIONS_TEST_TO
    assert sent.json()["status"] == "sent"
    assert len(captured) == 1
    assert captured[0].to == OPERATIONS_TEST_TO
    assert captured[0].subject.startswith("[TEST] ")
    assert "Riley Sample" in captured[0].text
    assert "msmith@" not in captured[0].to
    for kind, greeting in (("first", "Hi Riley,"), ("due", "Hi Jordan,")):
        captured.clear()
        response = client.post(
            "/hr/time/settings/email-test/send",
            headers=_alice(),
            json={"kind": kind, "sample": True},
        )
        assert response.status_code == 200, response.text
        assert captured[0].to == OPERATIONS_TEST_TO
        assert greeting in captured[0].text
        assert TIME_ENTRY_URL in captured[0].text
        assert TIME_ENTRY_URL in captured[0].html
    assert client.post(
        "/hr/time/settings/email-test/send",
        headers=_auth(_melissa()),
        json={"kind": "summary", "sample": True},
    ).status_code == 403
    _enter(client, _jordan(), 5, 1)
    captured.clear()
    live = client.post(
        "/hr/time/settings/email-test/send",
        headers=_alice(),
        json={"kind": "summary", "sample": False},
    )
    assert live.status_code == 200, live.text
    assert captured[0].to == OPERATIONS_TEST_TO
    assert "Jordan Lee" in captured[0].text
    assert "Sam Rivera" in captured[0].text
    assert "1 of 2 people have submitted hours" in captured[0].text
    assert "week=2026-11-20" in captured[0].text
    assert captured[0].text.index("Jordan Lee") < captured[0].text.index("Not yet submitted")
    after = client.get("/hr/time/settings", headers=_alice()).json()
    assert after["participant_emails"] == before["participant_emails"]
    assert after["automation_enabled"] == before["automation_enabled"]
    assert after["summary_recipient"] == before["summary_recipient"]
    page = Path("app/static/index.html").read_text(encoding="utf-8")
    assert "Send test summary" in page
    assert "Use sample names (Riley Sample, Jordan Example)" in page
    assert 'data.saved ? "Settings saved for this practice."' not in page


def test_real_schedule_and_test_copies_use_november_9_through_13(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    from app.hr.time_email import OPERATIONS_TEST_TO
    from app.hr.time_entry import pay_week_ending, payroll_thursday
    from app.hr.time_mail import clear_mailer_for_tests

    eastern = ZoneInfo("America/New_York")
    wednesday = datetime(2026, 11, 18, 9, 0, tzinfo=eastern)
    thursday_heads_up = datetime(2026, 11, 19, 9, 0, tzinfo=eastern)
    monday_summary = datetime(2026, 11, 23, 8, 0, tzinfo=eastern)
    time_store.reset()
    _roster()
    set_clock(wednesday)
    _save_settings(client)
    captured: list[OutboundMail] = []

    def fake_send(_practice_id: str, message: OutboundMail) -> MailResult:
        captured.append(message)
        return MailResult(status="sent", detail="ok", provider_id="hours-test")

    monkeypatch.setattr("app.hr.gmail_oauth.deliver_self_test_message", fake_send)
    try:
        for moment in (wednesday, thursday_heads_up):
            set_clock(moment)
            week = pay_week_ending(moment)
            assert week.isoformat() == "2026-11-20"
            me = client.get("/hr/time/me", headers=_alice()).json()
            assert me["week"]["week_ending"] == "2026-11-20"
            assert me["week"]["label"].startswith("Monday, November 16, 2026")
            assert "Friday, November 20, 2026" in me["week"]["label"]
            assert me["week"]["payroll_date"] == "2026-11-23"
            assert "week=2026-11-20" in me["week"]["dashboard_url"]
            assert "Friday, November 20, 2026 at 11:59 PM ET" in me["week"]["deadline_label"]
            captured.clear()
            preview = client.post(
                "/hr/time/settings/email-test/preview",
                headers=_alice(),
                json={"kind": "summary", "sample": True},
            )
            assert preview.status_code == 200, preview.text
            shown = preview.json()
            assert shown["to"] == OPERATIONS_TEST_TO
            assert "Monday, November 16, 2026" in shown["subject"]
            assert "Friday, November 20, 2026" in shown["subject"]
            assert "week=2026-11-20" in shown["body"]
            assert "week=2026-11-20" in shown["html"]
            assert "Summary: Monday, November 23, 2026" in shown["body"]
            assert "Riley Sample" in shown["body"]
            assert "Jordan Lee" not in shown["body"]
            first = client.post(
                "/hr/time/settings/email-test/preview",
                headers=_alice(),
                json={"kind": "first", "sample": True},
            ).json()
            due = client.post(
                "/hr/time/settings/email-test/preview",
                headers=_alice(),
                json={"kind": "due", "sample": True},
            ).json()
            assert first["subject"].startswith("[TEST] Weekly hours are due tomorrow")
            assert due["subject"].startswith("[TEST] Enter your weekly hours today")
            assert "Monday, November 16, 2026" in first["body"]
            assert "Summary: Monday, November 23, 2026" in due["body"]
            assert "Deadline: Friday, November 20, 2026 at 11:59 PM ET" in due["body"]
            assert TIME_ENTRY_URL in first["html"]
        set_clock(monday_summary)
        payroll_preview = client.post(
            "/hr/time/settings/email-test/preview",
            headers=_alice(),
            json={"kind": "summary", "sample": True},
        ).json()
        assert "Summary:" in payroll_preview["body"]
        mailer = RecordingMailer()
        set_mailer_for_tests(mailer)
        heads_up_result = run_tick(mailer=mailer, now=thursday_heads_up)
        assert heads_up_result["sent"] == 2, heads_up_result
        assert {message.to for message in mailer.sent} == {"jordan@heart4change.org", "sam@heart4change.org"}
        assert all("Monday, November 16, 2026" in message.text for message in mailer.sent)
        mailer.sent.clear()
        run_tick(mailer=mailer, now=monday_summary)
        summaries = [message for message in mailer.sent if message.subject.startswith("Payroll hours are ready")]
        assert len(summaries) == 1
        assert summaries[0].to == MELISSA_EMAIL
        assert "Monday, November 16, 2026" in summaries[0].text
        assert "Friday, November 20, 2026" in summaries[0].text
        assert "Summary: Monday, November 23, 2026" in summaries[0].text
        assert "week=2026-11-20" in summaries[0].text
        assert "Hi Melissa," in summaries[0].text
    finally:
        clear_mailer_for_tests()
        set_clock(None)


def test_past_overdue_week_can_be_submitted_late_and_stops_that_reminder(client: TestClient) -> None:
    from pathlib import Path

    from app.hr.time_entry import APPROVED_WEEK_MESSAGE, render_overdue, schedule_for, staff_week_url

    when = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
    set_clock(when)
    try:
        _roster()
        _save_settings(client)
        _seed_existing_hours("2026-11-20", "jordan@heart4change.org", "Jordan Lee", 8 * 60)
        me = client.get("/hr/time/me", headers=_auth(_jordan()))
        assert me.status_code == 200, me.text
        body = me.json()
        overdue = [row["week_ending"] for row in body["overdue_weeks"]]
        assert overdue == ["2026-11-27"]
        assert "2026-11-06" not in overdue
        assert "2026-12-04" not in overdue
        opened = [row["week_ending"] for row in body["open_weeks"]]
        assert "2026-11-20" in opened
        assert "2026-11-06" not in opened
        chosen = client.get("/hr/time/me?week=2026-11-23", headers=_auth(_jordan()))
        assert chosen.json()["week"]["week_ending"] == "2026-11-27"
        assert chosen.json()["week"]["short_label"] == "Nov 23–27, 2026"
        assert chosen.json()["can_edit"] is True
        saved = _enter(client, _jordan(), 1, 10, week="2026-11-27")
        assert saved.status_code == 200, saved.text
        entered = saved.json()
        assert entered["late"] is True
        assert entered["rounded_minutes"] == 75
        assert entered["submitted_at"]
        again = client.get("/hr/time/me", headers=_auth(_jordan())).json()
        assert again["overdue_weeks"] == []
        assert any(row["week_ending"] == "2026-11-27" and row["late"] for row in again["history"])
        report = client.get("/hr/time/week?week_ending=2026-11-27", headers=_auth(_melissa()))
        assert report.status_code == 200, report.text
        jordan = next(row for row in report.json()["rows"] if row["email"] == "jordan@heart4change.org")
        assert jordan["status"] == "late"
        refused = _enter(client, _alice_user(), 2, 0, week="2026-11-27", for_email="jordan@heart4change.org")
        assert refused.status_code == 422
        fixed = client.post(
            "/hr/time/entries",
            headers=_alice(),
            json={
                "week_ending": "2026-11-27",
                "hours": 2,
                "minutes": 0,
                "for_email": "jordan@heart4change.org",
                "reason": "payroll correction",
            },
        )
        assert fixed.status_code == 200, fixed.text
        audit = report.json()  # stale
        fresh = client.get("/hr/time/week?week_ending=2026-11-27", headers=_auth(_melissa())).json()
        change = fresh["audits"][-1]
        assert change["before_minutes"] == 70
        assert change["after_minutes"] == 120
        assert change["reason"] == "payroll correction"
        assert change["late"] is True
        spec = schedule_for(date(2026, 11, 27))
        _subject, text, html = render_overdue(spec, "Jordan Lee", date(2026, 11, 30))
        link = staff_week_url(date(2026, 11, 27))
        assert link == "https://clynotion.com/#time?week=2026-11-23"
        assert link in text
        assert link in html
        page = Path("app/static/index.html").read_text(encoding="utf-8")
        assert "Overdue weeks" in page
        assert "Enter hours for " in page
        assert "#time?week=" in page
        assert APPROVED_WEEK_MESSAGE
        _ = audit
    finally:
        set_clock(None)
