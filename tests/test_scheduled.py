"""`dbr scheduled`, the main job's 15-minute check, with a fixed clock. Offline: recording
stand-ins for the two steps, or the real steps on the fixture searcher and saved mail."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from dbr import cli
from dbr.evidence import EvidenceLog
from dbr.household_settings import (
    HouseholdSettings,
    Schedule,
    dump_settings,
    load_settings,
    settings_path,
)
from dbr.mail.vault import IMAP_SECRET, MemorySecretStore

from .conftest import EXAMPLE, FIXTURES, NAMES

HID = "example-family"
NOW = datetime(2026, 12, 15, 13, 0, 5, tzinfo=UTC)
MAIL_ENV = (
    "DBR_SENDING_ENABLED",
    "AZURE_OPENAI_ENDPOINT",
    "DBR_HOUSEHOLD_FILE",
    "DBR_MAIL_VAULT_URI",
    "DBR_SMTP_HOST",
    "DBR_SMTP_USERNAME",
    "DBR_SMTP_PASSWORD",
    "DBR_IMAP_HOST",
    "DBR_IMAP_USERNAME",
    "DBR_IMAP_PASSWORD",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in MAIL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "_now", lambda: NOW)


def _write(data_dir, **fields) -> None:
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_settings(HouseholdSettings(household_id=HID, **fields)))


class Steps:
    """Stands in for `_inbox` and `_run`: records each call, its arguments, and the
    settings file as it was when the step began."""

    def __init__(self, data_dir) -> None:
        self.data_dir = data_dir
        self.calls: list[tuple[str, object, HouseholdSettings]] = []
        self.codes = {"inbox": 0, "cycle": 0}

    def step(self, name):
        async def run(args, settings):
            self.calls.append((name, args, load_settings(self.data_dir, HID)))
            return self.codes[name]

        return run

    @property
    def names(self) -> list[str]:
        return [n for n, _, _ in self.calls]


@pytest.fixture
def steps(tmp_path, monkeypatch):
    s = Steps(tmp_path)
    monkeypatch.setattr(cli, "_inbox", s.step("inbox"))
    monkeypatch.setattr(cli, "_run", s.step("cycle"))
    return s


def _scheduled(tmp_path, *extra: str) -> int:
    args = ["scheduled", "--household", str(EXAMPLE), "--data-dir", str(tmp_path)]
    return cli.main([*args, *extra])


MAILBOX = ("--mailbox-dir", str(FIXTURES / "mail"))
FIXTURE_CYCLE = (
    "--catalog",
    str(FIXTURES / "search_catalog.yaml"),
    "--searcher",
    "fixtures",
    "--fixtures",
    str(FIXTURES / "search"),
)


def test_off_by_default_runs_nothing_and_writes_nothing(tmp_path, steps, capsys):
    assert _scheduled(tmp_path, *MAILBOX) == 0
    out = capsys.readouterr().out
    assert "schedule off" in out and "not due" in out
    assert steps.calls == []
    assert not settings_path(tmp_path, HID).exists()


def test_off_never_runs_however_long_ago_the_last_cycle(tmp_path, steps, capsys):
    _write(tmp_path, schedule=Schedule.OFF, last_cycle_started_at=NOW - timedelta(400))
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.calls == [] and "not due" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("schedule", "days_ago", "due"),
    [
        (Schedule.WEEKLY, None, True),
        (Schedule.WEEKLY, 7, True),
        (Schedule.WEEKLY, 6, False),
        (Schedule.MONTHLY, None, True),
        (Schedule.MONTHLY, 30, True),
        (Schedule.MONTHLY, 29, False),
        (Schedule.MONTHLY, 7, False),
    ],
)
def test_weekly_and_monthly_due_and_not_due(tmp_path, steps, capsys, schedule, days_ago, due):
    # Started 30 seconds later in the day than this check: dates count, not hours.
    last = None if days_ago is None else NOW - timedelta(days=days_ago, seconds=-30)
    _write(tmp_path, schedule=schedule, last_cycle_started_at=last)
    assert _scheduled(tmp_path, *MAILBOX) == 0
    out = capsys.readouterr().out
    stored = load_settings(tmp_path, HID)
    # The inbox is read once a UTC day while the schedule is on.
    assert stored.last_inbox_started_at == NOW
    if due:
        assert steps.names == ["inbox", "cycle"]  # the inbox first, then the cycle
        assert "cycle: starting (due)" in out
        assert stored.last_cycle_started_at == NOW
        # The start was recorded before the cycle began.
        assert steps.calls[1][2].last_cycle_started_at == NOW
    else:
        assert steps.names == ["inbox"]
        assert "cycle: not due; next on or after" in out
        assert stored.last_cycle_started_at == last
    assert stored.schedule is schedule


def test_the_cycle_gets_the_same_options_as_dbr_run(tmp_path, steps):
    _write(tmp_path, schedule=Schedule.WEEKLY)
    assert _scheduled(tmp_path) == 0
    (_, args, _) = steps.calls[0]
    assert args.searcher == "browser"  # the default: the bundled flows, which are empty
    assert args.household == EXAMPLE and args.data_dir == tmp_path
    assert args.flows is None and args.fixtures is None


def test_the_inbox_is_skipped_without_a_mailbox(tmp_path, steps, capsys):
    _write(tmp_path, schedule=Schedule.WEEKLY)
    assert _scheduled(tmp_path) == 0
    out = capsys.readouterr().out
    assert "inbox: skipped (no mailbox is configured)" in out
    assert steps.names == ["cycle"]
    assert load_settings(tmp_path, HID).last_inbox_started_at is None


@pytest.mark.parametrize("variable", ["DBR_MAIL_VAULT_URI", "DBR_IMAP_HOST"])
def test_a_configured_mailbox_means_the_inbox_is_read(tmp_path, steps, monkeypatch, variable):
    value = "https://kv-example.vault.azure.net/" if "VAULT" in variable else "imap.example.test"
    monkeypatch.setenv(variable, value)
    _write(tmp_path, schedule=Schedule.WEEKLY, last_cycle_started_at=NOW - timedelta(1))
    assert _scheduled(tmp_path) == 0
    assert steps.names == ["inbox"]


@pytest.mark.parametrize("schedule", list(Schedule))
def test_a_cycle_request_runs_a_cycle_and_is_cleared_first(tmp_path, steps, schedule):
    _write(
        tmp_path,
        schedule=schedule,
        run_requested_at=NOW - timedelta(minutes=3),
        last_cycle_started_at=NOW - timedelta(days=1),
        last_inbox_started_at=NOW - timedelta(hours=1),
    )
    assert _scheduled(tmp_path, *MAILBOX) == 0
    # The inbox was read today already; the request asks for a cycle only.
    assert steps.names == ["cycle"]
    # Cleared and recorded before the cycle began.
    seen = steps.calls[0][2]
    assert seen.run_requested_at is None and seen.last_cycle_started_at == NOW
    stored = load_settings(tmp_path, HID)
    assert stored.run_requested_at is None and stored.last_cycle_started_at == NOW


def test_off_and_a_request_is_honoured_and_says_so_in_the_log(tmp_path, steps, capsys):
    _write(tmp_path, schedule=Schedule.OFF, run_requested_at=NOW - timedelta(minutes=14))
    assert _scheduled(tmp_path, *MAILBOX) == 0
    out = capsys.readouterr().out
    # Off means no scheduled work: no daily inbox read; the requested cycle still runs.
    assert steps.names == ["cycle"]
    assert "schedule off" in out and "cycle: starting (requested)" in out
    assert load_settings(tmp_path, HID).last_inbox_started_at is None


@pytest.mark.parametrize("schedule", list(Schedule))
def test_an_inbox_request_reads_the_inbox_only_and_is_cleared(tmp_path, steps, capsys, schedule):
    _write(
        tmp_path,
        schedule=schedule,
        inbox_requested_at=NOW - timedelta(minutes=5),
        last_cycle_started_at=NOW - timedelta(days=1),
        last_inbox_started_at=NOW - timedelta(hours=2),
    )
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox"]
    assert "inbox: starting (requested)" in capsys.readouterr().out
    seen = steps.calls[0][2]
    assert seen.inbox_requested_at is None and seen.last_inbox_started_at == NOW


def test_both_requests_read_the_inbox_before_the_cycle(tmp_path, steps):
    _write(
        tmp_path,
        run_requested_at=NOW - timedelta(minutes=2),
        inbox_requested_at=NOW - timedelta(minutes=1),
    )
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox", "cycle"]
    stored = load_settings(tmp_path, HID)
    assert stored.run_requested_at is None and stored.inbox_requested_at is None
    assert stored.last_inbox_started_at == NOW and stored.last_cycle_started_at == NOW


def test_the_daily_inbox_read_runs_once_per_utc_day(tmp_path, steps, monkeypatch, capsys):
    _write(
        tmp_path,
        schedule=Schedule.WEEKLY,
        last_cycle_started_at=NOW - timedelta(days=1),
        last_inbox_started_at=datetime(2026, 12, 14, 23, 59, tzinfo=UTC),
    )
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox"]
    # The next checks the same UTC day do nothing, and write nothing.
    before = settings_path(tmp_path, HID).read_text()
    for minutes in (15, 30, 600):
        monkeypatch.setattr(cli, "_now", lambda m=minutes: NOW + timedelta(minutes=m))
        assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox"]
    assert settings_path(tmp_path, HID).read_text() == before
    assert "inbox: not due (already read today)" in capsys.readouterr().out
    # The first check of the next UTC day reads it again.
    monkeypatch.setattr(cli, "_now", lambda: datetime(2026, 12, 16, 0, 0, 1, tzinfo=UTC))
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox", "inbox"]


@pytest.mark.parametrize(
    ("field", "work"), [("run_requested_at", "cycle"), ("inbox_requested_at", "inbox")]
)
def test_a_stale_request_is_dropped_with_a_note_and_nothing_runs(
    tmp_path, steps, capsys, field, work
):
    _write(tmp_path, **{field: NOW - timedelta(hours=2, seconds=1)})
    assert _scheduled(tmp_path, *MAILBOX) == 0
    out = capsys.readouterr().out
    assert f"{work}: the request of 2026-12-15 11:00 UTC was dropped (older than 2 hours)" in out
    assert steps.calls == []
    stored = load_settings(tmp_path, HID)
    assert getattr(stored, field) is None
    assert stored.last_cycle_started_at is None and stored.last_inbox_started_at is None


def test_a_request_just_two_hours_old_is_still_honoured(tmp_path, steps):
    _write(tmp_path, run_requested_at=NOW - timedelta(hours=2))
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["cycle"]


def test_a_newer_request_written_meanwhile_is_kept(tmp_path, steps, monkeypatch, capsys):
    """The check clears the request it saw, not one the web UI wrote after it read; the
    request changed since the first read, so this check runs nothing and the newer
    request waits for the next check."""
    first = NOW - timedelta(minutes=12)
    _write(tmp_path, run_requested_at=first)
    real = cli.claim_work
    newer = NOW - timedelta(seconds=1)

    def racing(data_dir, household_id, *args, **kwargs):
        path = settings_path(data_dir, household_id)
        current = load_settings(data_dir, household_id)
        if current.run_requested_at == first:
            path.write_text(dump_settings(current.model_copy(update={"run_requested_at": newer})))
        return real(data_dir, household_id, *args, **kwargs)

    monkeypatch.setattr(cli, "claim_work", racing)
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert "cycle: not started (another check started it first)" in capsys.readouterr().out
    assert steps.calls == []
    stored = load_settings(tmp_path, HID)
    assert stored.run_requested_at == newer  # waits for the next check
    assert stored.last_cycle_started_at is None
    # The next check honours it.
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["cycle"]


def test_a_second_check_in_between_means_only_one_runs(tmp_path, steps, monkeypatch, capsys):
    """Two checks read the same file (a long run overlapping the next check); the second
    claims and runs the cycle while the first waits between its read and its claim. The
    first then finds the start recorded and runs nothing."""
    _write(tmp_path, schedule=Schedule.WEEKLY, run_requested_at=NOW - timedelta(minutes=1))
    real = cli.load_settings
    first_read = threading.Event()
    second_done = threading.Event()
    reads: list[int] = []

    def slow_first(data_dir, household_id):
        stored = real(data_dir, household_id)
        reads.append(1)
        if len(reads) == 1:
            first_read.set()
            assert second_done.wait(10)
        return stored

    monkeypatch.setattr(cli, "load_settings", slow_first)
    codes: list[int] = []
    first = threading.Thread(target=lambda: codes.append(_scheduled(tmp_path)))
    first.start()
    assert first_read.wait(10)
    assert _scheduled(tmp_path) == 0  # the second check, in between
    second_done.set()
    first.join(10)
    assert codes == [0]
    assert steps.names == ["cycle"]  # once, not twice
    assert "cycle: not started (another check started it first)" in capsys.readouterr().out
    stored = load_settings(tmp_path, HID)
    assert stored.run_requested_at is None and stored.last_cycle_exit == 0


def test_each_step_records_its_end_and_exit_code(tmp_path, steps, monkeypatch):
    _write(tmp_path, schedule=Schedule.WEEKLY)
    steps.codes["cycle"] = 3
    end = NOW + timedelta(minutes=7)
    clock = iter([NOW, end, end])
    monkeypatch.setattr(cli, "_now", lambda: next(clock))
    assert _scheduled(tmp_path, *MAILBOX) == 3
    stored = load_settings(tmp_path, HID)
    assert stored.last_inbox_started_at == NOW and stored.last_inbox_finished_at == end
    assert stored.last_inbox_exit == 0
    assert stored.last_cycle_started_at == NOW and stored.last_cycle_finished_at == end
    assert stored.last_cycle_exit == 3
    # Started, not yet finished, while each step ran.
    assert steps.calls[0][2].last_inbox_finished_at is None


def test_an_inbox_step_that_raises_still_runs_the_claimed_cycle(
    tmp_path, steps, monkeypatch, capsys
):
    _write(tmp_path, schedule=Schedule.WEEKLY)

    async def broken(args, settings):
        raise ConnectionResetError("imap.example.test said something private")

    monkeypatch.setattr(cli, "_inbox", broken)
    assert _scheduled(tmp_path, *MAILBOX) == 1
    captured = capsys.readouterr()
    assert "dbr: inbox step failed: ConnectionResetError" in captured.err
    assert "private" not in captured.err + captured.out
    assert steps.names == ["cycle"]
    stored = load_settings(tmp_path, HID)
    assert stored.last_inbox_exit == 1 and stored.last_inbox_finished_at == NOW
    assert stored.last_cycle_exit == 0


def test_a_cycle_that_raises_still_records_a_failed_end(tmp_path, steps, monkeypatch):
    _write(tmp_path, run_requested_at=NOW - timedelta(minutes=1))

    async def broken(args, settings):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "_run", broken)
    with pytest.raises(RuntimeError):
        _scheduled(tmp_path, *MAILBOX)
    stored = load_settings(tmp_path, HID)
    assert stored.last_cycle_started_at == NOW and stored.last_cycle_exit == 1
    assert stored.last_cycle_finished_at == NOW


def test_a_request_far_ahead_of_this_clock_is_dropped_as_not_valid(tmp_path, steps, capsys):
    _write(tmp_path, run_requested_at=NOW + timedelta(days=2))
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert "cycle: the request of 2026-12-17 13:00 UTC was dropped (not valid" in (
        capsys.readouterr().out
    )
    assert steps.calls == []
    assert load_settings(tmp_path, HID).run_requested_at is None


def test_a_start_time_far_ahead_does_not_hold_the_schedule_back(tmp_path, steps):
    _write(
        tmp_path,
        schedule=Schedule.WEEKLY,
        last_cycle_started_at=NOW + timedelta(days=300),
        last_inbox_started_at=NOW + timedelta(days=300),
    )
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox", "cycle"]


def test_dbr_inbox_steps_aside_while_another_inbox_read_holds_the_lock(tmp_path, capsys):
    lock = cli.inbox_lock_path(tmp_path, HID)
    lock.parent.mkdir(parents=True)
    lock.write_text("held by the scheduled check")
    args = ["inbox", "--household", str(EXAMPLE), "--data-dir", str(tmp_path), *MAILBOX]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "inbox: another inbox read is running for this household; nothing read" in out
    assert not (tmp_path / "inbox" / f"{HID}.json").exists()  # InboxState untouched
    assert lock.read_text() == "held by the scheduled check"
    # Once it is released, the read goes ahead and leaves no lock behind.
    lock.unlink()
    assert cli.main(args) == 0
    assert (tmp_path / "inbox" / f"{HID}.json").exists() and not lock.exists()


def test_the_scheduled_inbox_step_takes_the_same_lock(tmp_path, capsys):
    _write(tmp_path, schedule=Schedule.WEEKLY, last_cycle_started_at=NOW - timedelta(1))
    lock = cli.inbox_lock_path(tmp_path, HID)
    lock.parent.mkdir(parents=True)
    lock.write_text("held by dbr inbox")
    assert _scheduled(tmp_path, *FIXTURE_CYCLE, *MAILBOX) == 0
    assert "another inbox read is running" in capsys.readouterr().out
    assert not (tmp_path / "inbox" / f"{HID}.json").exists()


def test_an_inbox_request_without_a_mailbox_is_skipped_and_cleared(tmp_path, steps, capsys):
    _write(tmp_path, inbox_requested_at=NOW - timedelta(minutes=1))
    assert _scheduled(tmp_path) == 0
    assert "inbox: skipped (no mailbox is configured)" in capsys.readouterr().out
    assert steps.calls == []
    stored = load_settings(tmp_path, HID)
    assert stored.inbox_requested_at is None and stored.last_inbox_started_at is None


def test_a_failed_step_is_the_exit_code_and_the_cycle_still_runs(tmp_path, steps):
    _write(tmp_path, schedule=Schedule.WEEKLY)
    steps.codes["inbox"] = 1
    assert _scheduled(tmp_path, *MAILBOX) == 1
    assert steps.names == ["inbox", "cycle"]


@pytest.mark.parametrize(
    "fields",
    [
        {"schedule": Schedule.WEEKLY},
        {"run_requested_at": NOW - timedelta(minutes=1)},
        {"inbox_requested_at": NOW - timedelta(minutes=1)},
    ],
)
def test_a_start_that_cannot_be_recorded_runs_nothing(tmp_path, steps, monkeypatch, capsys, fields):
    _write(tmp_path, **fields)

    def refuse(*args, **kwargs):
        raise PermissionError("/data/state/settings/example-family.yaml")

    monkeypatch.setattr(cli, "claim_work", refuse)
    assert _scheduled(tmp_path, *MAILBOX) == 2
    err = capsys.readouterr().err
    assert "settings file not written (PermissionError); nothing was run" in err
    assert "/data" not in err
    assert steps.calls == []


def test_an_invalid_settings_file_stops_without_echoing_it(tmp_path, steps, capsys):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("schedule: every-hour-please\n")
    assert _scheduled(tmp_path, *MAILBOX) == 2
    err = capsys.readouterr().err
    assert "schedule" in err and "every-hour-please" not in err
    assert steps.calls == []


def test_without_a_household_it_explains(tmp_path, steps, capsys):
    assert cli.main(["scheduled", "--data-dir", str(tmp_path)]) == 2
    assert "household" in capsys.readouterr().err and steps.calls == []


def test_end_to_end_on_fixtures_reads_saved_mail_then_runs_a_cycle(tmp_path, capsys):
    _write(tmp_path, schedule=Schedule.MONTHLY)
    code = _scheduled(tmp_path, *FIXTURE_CYCLE, *MAILBOX)
    out = capsys.readouterr().out
    assert code == 0
    assert f"household {HID} · inbox" in out  # dbr inbox's summary
    assert "cycle: starting (due)" in out and "sending off" in out
    assert out.index("· inbox") < out.index("cycle: starting")
    assert not any(n in out for n in NAMES)
    assert load_settings(tmp_path, HID).last_cycle_started_at == NOW


def test_the_inbox_step_reads_only_the_imap_document(tmp_path, monkeypatch, capsys):
    """The check reads untrusted mail first and never asks for the SMTP settings
    (with sending off, the cycle opens no mail vault at all)."""
    store = MemorySecretStore()
    monkeypatch.setenv("DBR_MAIL_VAULT_URI", "https://kv-example.vault.azure.net/")
    monkeypatch.setattr(cli, "store_for", lambda settings, client_id=None: store)
    _write(tmp_path, schedule=Schedule.WEEKLY)
    assert _scheduled(tmp_path, *FIXTURE_CYCLE) == 0
    out = capsys.readouterr().out
    assert store.reads == [IMAP_SECRET]
    assert "the mailbox is not set up yet" in out and "cycle: starting" in out


# --- a backlog of letters held back by a send limit ---------------------------------------


def test_a_backlog_runs_a_cycle_on_a_later_utc_day_whatever_the_schedule(tmp_path, steps, capsys):
    yesterday = NOW - timedelta(days=1)
    _write(
        tmp_path,
        schedule=Schedule.OFF,
        send_backlog_at=yesterday,
        last_cycle_started_at=yesterday,
    )
    assert _scheduled(tmp_path) == 0
    assert steps.names == ["cycle"]
    assert "cycle: starting (backlog)" in capsys.readouterr().out
    assert load_settings(tmp_path, HID).last_cycle_started_at == NOW


def test_a_backlog_waits_for_the_next_utc_day(tmp_path, steps, capsys):
    earlier_today = NOW - timedelta(hours=3)
    _write(
        tmp_path,
        schedule=Schedule.OFF,
        send_backlog_at=earlier_today,
        last_cycle_started_at=earlier_today,
    )
    assert _scheduled(tmp_path) == 0
    assert steps.calls == []


def test_a_backlog_runs_before_the_weekly_schedule_is_due(tmp_path, steps, capsys):
    yesterday = NOW - timedelta(days=1)
    _write(
        tmp_path,
        schedule=Schedule.WEEKLY,
        send_backlog_at=yesterday,
        last_cycle_started_at=yesterday,
        last_inbox_started_at=NOW,
    )
    assert _scheduled(tmp_path) == 0
    assert steps.names == ["cycle"] and "(backlog)" in capsys.readouterr().out


def test_no_backlog_no_extra_cycle(tmp_path, steps):
    _write(
        tmp_path,
        schedule=Schedule.WEEKLY,
        last_cycle_started_at=NOW - timedelta(days=1),
        last_inbox_started_at=NOW,
    )
    assert _scheduled(tmp_path) == 0
    assert steps.calls == []


def test_held_back_letters_go_out_on_later_days_and_never_twice(tmp_path, monkeypatch, capsys):
    """End to end on fixtures: both keys on, a daily limit of 3, five letters (four
    registry letters and one found listing). Day one sends three and records a backlog;
    the next day's check runs a cycle that sends the other two, skips the three already
    sent, and clears the backlog."""
    import dbr.evidence
    from dbr.outbox import RecordingTransport

    from .conftest import household_switch_on

    catalog = FIXTURES / "registry_catalog.yaml"
    clock = [NOW]
    monkeypatch.setattr(cli, "_now", lambda: clock[0])
    monkeypatch.setattr(dbr.evidence, "utcnow", lambda: clock[0])
    monkeypatch.setenv("DBR_SENDING_ENABLED", "true")
    monkeypatch.setenv("DBR_DAILY_SEND_LIMIT", "3")
    transport = RecordingTransport()
    monkeypatch.setattr(cli, "smtp_from_settings", lambda settings, household: transport)
    household_switch_on(tmp_path, catalog=catalog)
    cycle = (
        "--catalog",
        str(catalog),
        "--searcher",
        "fixtures",
        "--fixtures",
        str(FIXTURES / "search"),
    )

    run = ["run", "--household", str(EXAMPLE), "--data-dir", str(tmp_path), *cycle]
    assert cli.main(run) == 0
    out = capsys.readouterr().out
    assert len(transport.sent) == 3
    assert "held back for a later day: 2" in out and "Sending: on" in out
    assert load_settings(tmp_path, HID).send_backlog_at == NOW

    # Later the same UTC day the check runs nothing (the schedule is off).
    clock[0] = NOW + timedelta(hours=2)
    assert _scheduled(tmp_path, *cycle) == 0
    assert len(transport.sent) == 3

    # The next UTC day: a cycle for the backlog.
    clock[0] = NOW + timedelta(days=1)
    assert _scheduled(tmp_path, *cycle) == 0
    out = capsys.readouterr().out
    assert "cycle: starting (backlog)" in out
    assert len(transport.sent) == 5
    assert len({(m["to"], m["subject"]) for m in transport.sent}) == 5  # none twice
    assert load_settings(tmp_path, HID).send_backlog_at is None
    statuses = [x["status"] for x in EvidenceLog(tmp_path, HID).read() if x["step"] == "outbox"]
    assert statuses.count("sent") == 5 and statuses.count("deferred") == 2
    assert statuses.count("skipped") == 3  # the day-one letters, already sent
    assert not any(n in out for n in NAMES)

    # A day later nothing is due, and nothing is sent again.
    clock[0] = NOW + timedelta(days=2)
    assert _scheduled(tmp_path, *cycle) == 0
    assert len(transport.sent) == 5


def test_dbr_run_steps_aside_while_another_cycle_holds_the_lock(tmp_path, capsys):
    lock = cli.cycle_lock_path(tmp_path, HID)
    lock.parent.mkdir(parents=True)
    lock.write_text("held by the scheduled check")
    args = ["run", "--household", str(EXAMPLE), "--data-dir", str(tmp_path), *FIXTURE_CYCLE]
    assert cli.main(args) == 0
    assert "run: another cycle is running for this household; nothing run" in (
        capsys.readouterr().out
    )
    assert not (tmp_path / "evidence").exists()  # nothing ran, nothing logged
    assert lock.read_text() == "held by the scheduled check"
    # Once it is released, the cycle runs and leaves no lock behind.
    lock.unlink()
    assert cli.main(args) == 0
    assert not lock.exists()
