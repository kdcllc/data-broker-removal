"""The per-household settings file: the schedule, the run times and how they are written."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import yaml

from dbr.household_settings import (
    REQUEST_TTL,
    HouseholdSettings,
    Schedule,
    SettingsError,
    dump_settings,
    load_settings,
    recent,
    settings_path,
    update_settings,
)

HID = "example-family"
NOW = datetime(2026, 12, 15, 13, 0, 5, tzinfo=UTC)


def _at(days: float = 0, **kw) -> datetime:
    return NOW - timedelta(days=days, **kw)


def test_no_file_means_the_defaults_schedule_off(tmp_path):
    s = load_settings(tmp_path, HID)
    assert s.schedule is Schedule.OFF and s.household_id == HID
    assert s.cycle_reason(NOW) is None and s.next_cycle_on() is None
    assert settings_path(tmp_path, HID) == tmp_path / "settings" / f"{HID}.yaml"


@pytest.mark.parametrize(
    ("schedule", "last", "reason"),
    [
        (Schedule.OFF, None, None),
        (Schedule.OFF, _at(400), None),
        (Schedule.WEEKLY, None, "due"),  # never ran: the next check runs one
        (Schedule.WEEKLY, _at(7), "due"),
        # Started a few seconds later in the day a week ago: dates count, not hours,
        # so the weekly cycle does not slip a day.
        (Schedule.WEEKLY, _at(7) + timedelta(seconds=30), "due"),
        (Schedule.WEEKLY, _at(6), None),
        (Schedule.WEEKLY, _at(1), None),
        (Schedule.MONTHLY, None, "due"),
        (Schedule.MONTHLY, _at(30), "due"),
        (Schedule.MONTHLY, _at(29), None),
        (Schedule.MONTHLY, _at(7), None),
    ],
)
def test_schedule_due_and_not_due(schedule, last, reason):
    s = HouseholdSettings(household_id=HID, schedule=schedule, last_cycle_started_at=last)
    assert s.cycle_reason(NOW) == reason


def test_next_cycle_date():
    last = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    weekly = HouseholdSettings(household_id=HID, schedule="weekly", last_cycle_started_at=last)
    assert weekly.next_cycle_on().isoformat() == "2026-12-08"
    monthly = weekly.model_copy(update={"schedule": Schedule.MONTHLY})
    assert monthly.next_cycle_on().isoformat() == "2026-12-31"


@pytest.mark.parametrize("schedule", list(Schedule))
def test_a_fresh_request_is_honoured_whatever_the_schedule(schedule):
    s = HouseholdSettings(
        household_id=HID,
        schedule=schedule,
        run_requested_at=_at(minutes=5),
        inbox_requested_at=_at(minutes=5),
        last_cycle_started_at=_at(2),
        last_inbox_started_at=_at(minutes=1),
    )
    assert s.request("cycle", NOW) == "pending" and s.cycle_reason(NOW) == "requested"
    assert s.request("inbox", NOW) == "pending" and s.inbox_reason(NOW) == "requested"
    assert s.stale_requests(NOW) == []


def test_a_request_older_than_two_hours_is_stale_and_not_honoured():
    assert timedelta(hours=2) == REQUEST_TTL
    old = HouseholdSettings(
        household_id=HID,
        run_requested_at=NOW - REQUEST_TTL - timedelta(seconds=1),
        inbox_requested_at=NOW - REQUEST_TTL - timedelta(seconds=1),
    )
    assert old.request("cycle", NOW) == "stale" and old.cycle_reason(NOW) is None
    assert old.request("inbox", NOW) == "stale" and old.inbox_reason(NOW) is None
    assert old.stale_requests(NOW) == ["cycle", "inbox"]
    edge = HouseholdSettings(household_id=HID, run_requested_at=NOW - REQUEST_TTL)
    assert edge.request("cycle", NOW) == "pending"
    ahead = HouseholdSettings(household_id=HID, run_requested_at=NOW + timedelta(minutes=1))
    assert ahead.request("cycle", NOW) == "pending"  # ahead of this clock
    assert HouseholdSettings(household_id=HID).request("cycle", NOW) is None


@pytest.mark.parametrize(
    ("schedule", "last_inbox", "reason"),
    [
        (Schedule.OFF, None, None),  # off: no daily read
        (Schedule.WEEKLY, None, "daily"),
        (Schedule.MONTHLY, None, "daily"),
        (Schedule.WEEKLY, datetime(2026, 12, 14, 23, 59, tzinfo=UTC), "daily"),
        (Schedule.WEEKLY, datetime(2026, 12, 15, 0, 0, tzinfo=UTC), None),
        (Schedule.MONTHLY, _at(minutes=15), None),
    ],
)
def test_the_daily_inbox_read_is_due_once_per_utc_day(schedule, last_inbox, reason):
    s = HouseholdSettings(household_id=HID, schedule=schedule, last_inbox_started_at=last_inbox)
    assert s.inbox_reason(NOW) == reason


def test_rate_limit_window():
    assert recent(_at(minutes=9), NOW)
    assert not recent(_at(minutes=10), NOW)
    assert recent(NOW + timedelta(minutes=1), NOW)  # ahead of this clock: recent
    assert not recent(None, NOW)


def test_update_writes_atomically_with_a_backup_and_keeps_unknown_fields(tmp_path):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text(f"household_id: {HID}\nschedule: weekly\nfuture_setting: kept\n")
    original = path.read_text()
    saved = update_settings(
        tmp_path, HID, lambda s: s.model_copy(update={"last_cycle_started_at": NOW}), now=NOW
    )
    assert saved.schedule is Schedule.WEEKLY
    data = yaml.safe_load(path.read_text())
    assert data["future_setting"] == "kept"  # an older image never drops a newer setting
    assert data["last_cycle_started_at"].startswith("2026-12-15T13:00:05")
    backups = list((tmp_path / "backups").glob("settings-*.yaml"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert (path.stat().st_mode & 0o777) == 0o600
    assert ((tmp_path / "backups").stat().st_mode & 0o777) == 0o700
    assert not list(path.parent.glob(".*tmp"))


def test_update_without_a_file_creates_it_and_takes_no_backup(tmp_path):
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"schedule": "monthly"}))
    assert load_settings(tmp_path, HID).schedule is Schedule.MONTHLY
    assert not (tmp_path / "backups").exists()


def test_a_concurrent_write_is_not_lost(tmp_path):
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"schedule": "weekly"}))
    path = settings_path(tmp_path, HID)
    calls = []

    def change(s):
        if not calls:
            # Someone else (the job) writes while this change is being made.
            other = s.model_copy(update={"last_inbox_started_at": NOW})
            path.write_text(dump_settings(other))
        calls.append(1)
        return s.model_copy(update={"schedule": Schedule.MONTHLY})

    saved = update_settings(tmp_path, HID, change)
    assert len(calls) == 2
    assert saved.schedule is Schedule.MONTHLY and saved.last_inbox_started_at == NOW


@pytest.mark.parametrize(
    "text",
    [
        "schedule: hourly\n",
        "- a list\n",
        "last_cycle_started_at: 2026-12-01T10:00:00\n",  # no time zone
        "schedule: [\n",
        "household_id: another-family\n",
    ],
)
def test_an_invalid_file_is_refused_without_echoing_values(tmp_path, text):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text(text)
    with pytest.raises(SettingsError) as err:
        load_settings(tmp_path, HID)
    assert "hourly" not in str(err.value) and "another-family" not in str(err.value)
    with pytest.raises(SettingsError):
        update_settings(tmp_path, HID, lambda s: s)
    assert path.read_text() == text  # never overwritten


def test_owner_version_ignores_the_jobs_times():
    a = HouseholdSettings(household_id=HID, schedule="weekly")
    b = a.model_copy(update={"last_cycle_started_at": NOW, "last_inbox_started_at": NOW})
    assert a.owner_version() == b.owner_version()
    c = a.model_copy(update={"schedule": Schedule.MONTHLY})
    assert c.owner_version() != a.owner_version()


def test_the_settings_file_holds_no_personal_data(tmp_path):
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"last_cycle_started_at": NOW}))
    assert set(yaml.safe_load(settings_path(tmp_path, HID).read_text())) == {
        "household_id",
        "schedule",
        "last_cycle_started_at",
    }
