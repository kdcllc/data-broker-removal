"""The per-household settings file: the schedule, the run times and how they are written."""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from dbr import household_settings
from dbr.household_settings import (
    JOB_TIMEOUT,
    REQUEST_TTL,
    HouseholdSettings,
    Schedule,
    SettingsError,
    claim_work,
    dump_settings,
    load_settings,
    lock_path,
    recent,
    record_finish,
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
    assert s.cycle_reason(NOW) is None and s.next_cycle_on(NOW) is None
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
    assert weekly.next_cycle_on(NOW).isoformat() == "2026-12-08"
    monthly = weekly.model_copy(update={"schedule": Schedule.MONTHLY})
    assert monthly.next_cycle_on(NOW).isoformat() == "2026-12-31"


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
    assert ahead.request("cycle", NOW) == "pending"  # slightly ahead of this clock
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
    assert recent(NOW + timedelta(minutes=1), NOW)  # slightly ahead: recent
    assert recent(NOW + timedelta(minutes=5), NOW)
    # More than five minutes ahead is not valid: not recent, so it blocks nothing.
    assert not recent(NOW + timedelta(minutes=5, seconds=1), NOW)
    assert not recent(NOW + timedelta(days=365), NOW)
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


def test_a_write_without_the_lock_meanwhile_is_not_lost(tmp_path):
    """The last guard, for a writer that takes no lock (a hand edit): the file is read
    again before the write and the change applied again to the newer version."""
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"schedule": "weekly"}))
    path = settings_path(tmp_path, HID)
    calls = []

    def change(s):
        if not calls:
            other = s.model_copy(update={"last_inbox_started_at": NOW})
            path.write_text(dump_settings(other))
        calls.append(1)
        return s.model_copy(update={"schedule": Schedule.MONTHLY})

    saved = update_settings(tmp_path, HID, change)
    assert len(calls) == 2
    assert saved.schedule is Schedule.MONTHLY and saved.last_inbox_started_at == NOW


def test_another_writer_waits_for_the_lock_between_the_read_and_the_write(tmp_path):
    """The window between the re-read and the write: a second writer is held at the
    lock until the first has written, then applies its change to the new file."""
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"schedule": "weekly"}))
    lock = lock_path(tmp_path, HID)
    second_changed = threading.Event()
    done: list[HouseholdSettings] = []

    def second() -> None:
        def change(s):
            second_changed.set()
            return s.model_copy(update={"last_inbox_started_at": NOW})

        done.append(update_settings(tmp_path, HID, change))

    other = threading.Thread(target=second)

    def first(s):
        assert lock.exists()  # held from the read to the write
        other.start()
        # The other writer is blocked: its change has not run while this one holds the
        # lock.
        assert not second_changed.wait(0.4)
        return s.model_copy(update={"schedule": Schedule.MONTHLY})

    update_settings(tmp_path, HID, first)
    other.join(5)
    assert second_changed.is_set() and done
    stored = load_settings(tmp_path, HID)
    assert stored.schedule is Schedule.MONTHLY and stored.last_inbox_started_at == NOW
    assert not lock.exists()  # always removed


def test_a_stale_lock_is_taken_over(tmp_path):
    lock = lock_path(tmp_path, HID)
    lock.parent.mkdir(parents=True)
    lock.write_text("left by a job killed at its timeout")
    old = time.time() - 61
    os.utime(lock, (old, old))
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"schedule": "weekly"}))
    assert load_settings(tmp_path, HID).schedule is Schedule.WEEKLY
    assert not lock.exists()


def test_a_held_lock_times_out_with_a_one_line_error(tmp_path, monkeypatch):
    monkeypatch.setattr(household_settings, "LOCK_WAIT_SECONDS", 0.3)
    lock = lock_path(tmp_path, HID)
    lock.parent.mkdir(parents=True)
    lock.write_text("held")
    began = time.monotonic()
    with pytest.raises(SettingsError) as err:
        update_settings(tmp_path, HID, lambda s: s.model_copy(update={"schedule": "weekly"}))
    assert 0.25 <= time.monotonic() - began < 3
    message = str(err.value)
    assert "locked by another writer" in message and "\n" not in message
    assert str(tmp_path) not in message
    assert lock.read_text() == "held"  # someone else's lock is left alone
    assert not settings_path(tmp_path, HID).exists()


def test_the_lock_is_removed_when_the_change_fails(tmp_path):
    def boom(s):
        raise RuntimeError("change failed")

    with pytest.raises(RuntimeError):
        update_settings(tmp_path, HID, boom)
    assert not lock_path(tmp_path, HID).exists()


def test_claim_drops_work_another_check_started_since_the_first_read(tmp_path):
    seen = HouseholdSettings(
        household_id=HID, schedule="weekly", run_requested_at=NOW - timedelta(minutes=3)
    )
    settings_path(tmp_path, HID).parent.mkdir(parents=True)
    settings_path(tmp_path, HID).write_text(dump_settings(seen))
    # The first claim wins; a second check that read the same file claims nothing.
    first = claim_work(tmp_path, HID, seen, ["inbox", "cycle"], ["cycle"], now=NOW)
    assert first == {"inbox", "cycle"}
    later = NOW + timedelta(seconds=20)
    assert claim_work(tmp_path, HID, seen, ["inbox", "cycle"], ["cycle"], now=later) == set()
    stored = load_settings(tmp_path, HID)
    assert stored.last_cycle_started_at == NOW and stored.last_inbox_started_at == NOW
    assert stored.run_requested_at is None


def test_claim_drops_work_whose_request_changed(tmp_path):
    seen = HouseholdSettings(household_id=HID, run_requested_at=NOW - timedelta(minutes=3))
    newer = seen.model_copy(update={"run_requested_at": NOW - timedelta(seconds=5)})
    settings_path(tmp_path, HID).parent.mkdir(parents=True)
    settings_path(tmp_path, HID).write_text(dump_settings(newer))
    assert claim_work(tmp_path, HID, seen, ["cycle"], ["cycle"], now=NOW) == set()
    stored = load_settings(tmp_path, HID)
    assert stored.run_requested_at == newer.run_requested_at  # kept for the next check
    assert stored.last_cycle_started_at is None


def test_a_finish_is_recorded_only_for_its_own_start(tmp_path):
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"last_cycle_started_at": NOW}))
    end = NOW + timedelta(minutes=20)
    assert record_finish(tmp_path, HID, "cycle", NOW, 0, now=end)
    stored = load_settings(tmp_path, HID)
    assert stored.last_cycle_finished_at == end and stored.last_cycle_exit == 0
    # A newer run started meanwhile: an older run's end is not written over it.
    newer = NOW + timedelta(minutes=30)
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"last_cycle_started_at": newer}))
    assert not record_finish(tmp_path, HID, "cycle", NOW, 1, now=newer + timedelta(1))
    assert load_settings(tmp_path, HID).last_cycle_exit == 0


def test_run_states():
    s = HouseholdSettings(household_id=HID)
    assert s.run_state("cycle", NOW) == "never"
    started = NOW - timedelta(minutes=10)
    s = s.model_copy(update={"last_cycle_started_at": started})
    assert s.run_state("cycle", NOW) == "running"
    assert s.run_state("cycle", started + JOB_TIMEOUT + timedelta(seconds=1)) == "did_not_finish"
    # An older finish is the previous run's.
    s = s.model_copy(update={"last_cycle_finished_at": started - timedelta(1)})
    assert s.run_state("cycle", NOW + JOB_TIMEOUT) == "did_not_finish"
    s = s.model_copy(update={"last_cycle_finished_at": NOW, "last_cycle_exit": 1})
    assert s.run_state("cycle", NOW) == "finished"
    ahead = HouseholdSettings(household_id=HID, last_inbox_started_at=NOW + timedelta(hours=1))
    assert ahead.run_state("inbox", NOW) == "invalid"


def test_times_far_ahead_of_this_clock_are_not_valid_and_block_nothing():
    far = NOW + timedelta(minutes=5, seconds=1)
    s = HouseholdSettings(
        household_id=HID,
        schedule="weekly",
        run_requested_at=far,
        inbox_requested_at=NOW + timedelta(days=30),
        last_cycle_started_at=far,
        last_inbox_started_at=far,
    )
    assert s.request("cycle", NOW) == "invalid" and s.request("inbox", NOW) == "invalid"
    assert s.stale_requests(NOW) == ["cycle", "inbox"]  # dropped by the next check
    # A start in the future does not hold the schedule back for ever.
    assert s.next_cycle_on(NOW) is None and s.cycle_reason(NOW) == "due"
    assert s.inbox_reason(NOW) == "daily"
    # Within five minutes, clocks that differ a little: still counted.
    near = s.model_copy(
        update={
            "last_cycle_started_at": NOW + timedelta(minutes=5),
            "last_inbox_started_at": NOW + timedelta(minutes=5),
        }
    )
    assert near.cycle_reason(NOW) is None and near.inbox_reason(NOW) is None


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
        "sending_requested",
        "disabled_brokers",
        "enabled_brokers",
    }


def test_owner_choices_round_trip_and_unknown_fields_are_kept(tmp_path):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("future_field: kept\n")
    update_settings(
        tmp_path,
        HID,
        lambda s: s.model_copy(
            update={
                "sending_requested": True,
                "sending_requested_at": NOW,
                "sending_requested_by": "0123456789ab",
                "disabled_brokers": ["spokeo"],
                "letter_intro": "Hello again.",
                "letter_closing": "Thanks.",
            }
        ),
        now=NOW,
    )
    s = load_settings(tmp_path, HID)
    assert s.notes == [] and s.sending_requested and s.sending_requested_at == NOW
    assert s.sending_requested_by == "0123456789ab" and s.disabled_brokers == ["spokeo"]
    assert (s.letter_intro, s.letter_closing) == ("Hello again.", "Thanks.")
    assert yaml.safe_load(path.read_text())["future_field"] == "kept"


@pytest.mark.parametrize(
    ("text", "note"),
    [
        ("sending_requested: maybe\n", "sending_requested: not valid, read as the default"),
        ("sending_requested_at: soon\n", "sending_requested_at: not valid, read as the default"),
        ("sending_requested_by: Avery\n", "sending_requested_by: not valid, read as the default"),
        ("disabled_brokers: [Spokeo Inc]\n", "disabled_brokers: not valid, read as the default"),
        ("letter_intro: [1, 2]\n", "letter_intro: not valid, read as the default"),
        ("letter_closing: 'call 555-0100: ok'\n", None),
        ("letter_closing: 'Email: avery@example.test'\n", "letter_closing: breaks a wording rule"),
    ],
)
def test_a_bad_owner_choice_reads_as_its_default_with_a_note_and_no_value(tmp_path, text, note):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("schedule: weekly\n" + text)
    s = load_settings(tmp_path, HID)  # never raises for these fields
    assert s.schedule is Schedule.WEEKLY
    if note is None:
        assert s.notes == []
        return
    assert len(s.notes) == 1 and s.notes[0].startswith(note)
    assert not s.sending_requested
    for word in ("maybe", "soon", "Avery", "Spokeo", "avery@"):
        assert word not in s.notes[0]


# --- retired letter mode, opt-in brokers, the letters pass ---------------------------------


def _write_raw(tmp_path, text):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_an_old_file_reads_with_the_new_defaults(tmp_path):
    _write_raw(tmp_path, f"household_id: {HID}\nschedule: weekly\n")
    s = load_settings(tmp_path, HID)
    assert s.enabled_brokers == [] and s.notes == []


@pytest.mark.parametrize("value", ["matched", "direct", "everything"])
def test_a_retired_letter_mode_loads_with_no_note_and_is_dropped_on_save(tmp_path, value):
    from dbr.household_settings import RETIRED_KEYS

    assert frozenset({"letter_mode"}) == RETIRED_KEYS
    _write_raw(
        tmp_path,
        f"household_id: {HID}\nsending_requested: true\nletter_mode: {value}\nfuture_field: kept\n",
    )
    s = load_settings(tmp_path, HID)
    assert s.notes == [] and s.sending_requested is True
    update_settings(tmp_path, HID, lambda x: x)
    saved = yaml.safe_load(settings_path(tmp_path, HID).read_text())
    assert "letter_mode" not in saved and saved["future_field"] == "kept"
    assert saved["sending_requested"] is True


def test_a_retired_letter_mode_does_not_turn_the_gate_off(tmp_path):
    from dbr.catalog import load_catalog
    from dbr.gate import load_gate
    from dbr.profiles import load_household

    from .conftest import EXAMPLE, household_switch_on

    household_switch_on(tmp_path)
    path = settings_path(tmp_path, HID)
    path.write_text(path.read_text() + "letter_mode: matched\n")
    assert load_settings(tmp_path, HID).notes == []
    gate, _ = load_gate(True, tmp_path, load_household(EXAMPLE), load_catalog())
    assert gate.on


def test_an_invalid_enabled_brokers_reads_as_empty_with_a_note(tmp_path):
    _write_raw(tmp_path, f"household_id: {HID}\nenabled_brokers: [Not A Slug]\n")
    s = load_settings(tmp_path, HID)
    assert s.enabled_brokers == []
    assert s.notes == ["enabled_brokers: not valid, read as the default"]


def test_brokers_off_holds_disabled_and_default_off_without_an_opt_in():
    from dbr.household_settings import default_off_ids
    from dbr.models import Broker, BrokerKind

    def b(i, **kw):
        return Broker(id=i, name=i, domain=f"{i}.test", kind=BrokerKind.PEOPLE_SEARCH, **kw)

    brokers = [b("a"), b("b", default_off=True), b("c", default_off=True)]
    assert default_off_ids(brokers) == {"b", "c"}
    s = HouseholdSettings(household_id=HID, disabled_brokers=["a"], enabled_brokers=["c"])
    assert s.brokers_off(brokers) == {"a", "b"}
    assert HouseholdSettings(household_id=HID).brokers_off(brokers) == {"b", "c"}


def test_the_letters_pass_is_due_daily_while_the_schedule_is_not_off():
    off = HouseholdSettings(household_id=HID)
    assert off.letters_reason(NOW) is None
    on = HouseholdSettings(household_id=HID, schedule=Schedule.WEEKLY)
    assert on.letters_reason(NOW) == "daily"
    same_day = on.model_copy(update={"last_letters_started_at": NOW - timedelta(hours=1)})
    assert same_day.letters_reason(NOW) is None
    yesterday = on.model_copy(update={"last_letters_started_at": NOW - timedelta(days=1)})
    assert yesterday.letters_reason(NOW) == "daily"


def test_the_letters_work_kind_is_claimed_and_finished_without_a_request(tmp_path):
    seen = load_settings(tmp_path, HID)
    assert seen.requested_at("letters") is None and seen.request("letters", NOW) is None
    assert claim_work(tmp_path, HID, seen, {"letters"}, set(), now=NOW) == {"letters"}
    assert record_finish(tmp_path, HID, "letters", NOW, 0, now=NOW)
    s = load_settings(tmp_path, HID)
    assert s.last_letters_exit == 0 and s.run_state("letters", NOW) == "finished"
