"""`dbr scheduled`, the main job's 15-minute check, with a fixed clock. Offline: recording
stand-ins for the two steps, or the real steps on the fixture searcher and saved mail."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from dbr import cli
from dbr.household_settings import (
    HouseholdSettings,
    Schedule,
    dump_settings,
    load_settings,
    settings_path,
    update_settings,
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
        self.codes = {"inbox": 0, "cycle": 0, "letters": 0}
        self.cycle_starts = True

    def step(self, name):
        async def run(args, settings):
            if name == "cycle":
                args.cycle_started = self.cycle_starts  # what the real `_run` reports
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
    monkeypatch.setattr(cli, "_letters", s.step("letters"))
    return s


def _scheduled(tmp_path, *extra: str) -> int:
    args = ["scheduled", "--household", str(EXAMPLE), "--data-dir", str(tmp_path)]
    return cli.main([*args, *extra])


MAILBOX = ("--mailbox-dir", str(FIXTURES / "mail"))
FIXTURE_CYCLE = (
    "--catalog",
    str(FIXTURES / "search_catalog.yaml"),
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
    _write(
        tmp_path,
        schedule=schedule,
        last_cycle_started_at=last,
        last_letters_started_at=NOW - timedelta(hours=1),
    )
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
    assert args.household == EXAMPLE and args.data_dir == tmp_path
    assert not hasattr(args, "searcher") and not hasattr(args, "fixtures")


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
    _write(
        tmp_path,
        schedule=Schedule.WEEKLY,
        last_cycle_started_at=NOW - timedelta(1),
        last_letters_started_at=NOW - timedelta(hours=1),
    )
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
        last_letters_started_at=NOW - timedelta(hours=1),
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
        last_letters_started_at=NOW - timedelta(hours=1),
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
    assert steps.names == ["inbox", "inbox", "letters"]  # the new day: inbox and letters again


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
    clock = iter([NOW, end, end, end])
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


def test_the_daily_letters_pass_runs_after_the_inbox_when_no_cycle_is_due(tmp_path, steps, capsys):
    _write(tmp_path, schedule=Schedule.WEEKLY, last_cycle_started_at=NOW - timedelta(days=1))
    steps.codes["letters"] = 0
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox", "letters"]
    stored = load_settings(tmp_path, HID)
    assert stored.last_letters_started_at == NOW and stored.last_letters_exit == 0
    assert "letters: starting (daily)" in capsys.readouterr().out
    # once per UTC day: the next check does not run it again
    steps.calls.clear()
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == []


def test_the_letters_pass_is_skipped_when_the_cycle_ran_in_this_check(tmp_path, steps, capsys):
    _write(tmp_path, schedule=Schedule.WEEKLY)
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == ["inbox", "cycle"]  # the cycle's own pass is the day's pass
    stored = load_settings(tmp_path, HID)
    assert stored.last_letters_started_at == NOW and stored.last_letters_finished_at is not None
    assert "letters: done by the cycle" in capsys.readouterr().out


def test_a_failed_inbox_step_does_not_stop_the_letters_pass(tmp_path, steps, monkeypatch):
    _write(tmp_path, schedule=Schedule.WEEKLY, last_cycle_started_at=NOW - timedelta(days=1))
    steps.codes["inbox"] = 1
    assert _scheduled(tmp_path, *MAILBOX) == 1
    assert steps.names == ["inbox", "letters"]


def test_with_the_schedule_off_no_letters_pass_runs(tmp_path, steps):
    _write(tmp_path, schedule=Schedule.OFF)
    assert _scheduled(tmp_path, *MAILBOX) == 0
    assert steps.names == []


def _due_cycle(tmp_path):
    _write(tmp_path, schedule=Schedule.WEEKLY)


def test_a_cycle_that_fails_before_it_starts_still_gets_the_letters_pass(tmp_path, steps, capsys):
    _due_cycle(tmp_path)
    steps.codes["cycle"] = 2
    steps.cycle_starts = False
    assert _scheduled(tmp_path, *MAILBOX) == 2
    assert steps.names == ["inbox", "cycle", "letters"]
    out = capsys.readouterr().out
    assert "letters: starting (cycle failed)" in out and "done by the cycle" not in out
    assert load_settings(tmp_path, HID).last_letters_exit == 0


@pytest.mark.parametrize("code", [1, 2])
def test_a_cycle_that_started_and_failed_runs_no_second_pass(tmp_path, steps, capsys, code):
    _due_cycle(tmp_path)
    steps.codes["cycle"] = code
    assert _scheduled(tmp_path, *MAILBOX) == code
    assert steps.names == ["inbox", "cycle"]
    out = capsys.readouterr().out
    assert f"letters: not run (cycle ended with code {code})" in out
    assert "done by the cycle" not in out


def test_a_cycle_whose_run_cycle_raises_ledger_error_runs_no_second_pass(
    tmp_path, monkeypatch, capsys
):
    from dbr.ledger import LedgerError

    async def boom(workflow, request):
        raise LedgerError("unreadable")

    letters: list[int] = []

    async def no_letters(args, settings):
        letters.append(1)
        return 0

    monkeypatch.setattr(cli, "run_cycle", boom)
    monkeypatch.setattr(cli, "_letters", no_letters)
    _write(tmp_path, schedule=Schedule.WEEKLY)
    assert _scheduled(tmp_path, *FIXTURE_CYCLE) == 2
    captured = capsys.readouterr()
    assert letters == []
    assert "letters: not run (cycle ended with code 2)" in captured.out
    assert "nothing was sent" not in captured.err and "may have been sent" in captured.err


def _fail_cycle_setup(monkeypatch):
    """The cycle's own catalog read fails (exit 2, before anything is queued); the letters
    pass reads the catalog on its own and still works."""
    import sys

    real = cli.load_catalog

    def load(path):
        if sys._getframe(1).f_code.co_name == "_run_locked":
            raise OSError("catalog unreadable")
        return real(path)

    monkeypatch.setattr(cli, "load_catalog", load)


def test_a_real_setup_failure_runs_the_letters_pass_with_the_gate_off(
    tmp_path, monkeypatch, capsys
):
    _fail_cycle_setup(monkeypatch)
    _write(tmp_path, schedule=Schedule.WEEKLY)
    assert _scheduled(tmp_path, *FIXTURE_CYCLE) == 2
    out = capsys.readouterr().out
    assert "letters: starting (cycle failed)" in out and "done by the cycle" not in out
    assert "Sending: off" in out


def test_a_setup_failure_with_the_gate_on_sends_a_due_reminder_once(tmp_path, monkeypatch, capsys):
    from dbr.ledger import Ledger, SendOutcome
    from dbr.models import Channel, LegalBasis, LetterKind, RemovalAction
    from dbr.outbox import RecordingTransport

    from .conftest import household_switch_on

    _fail_cycle_setup(monkeypatch)
    monkeypatch.setenv("DBR_SENDING_ENABLED", "true")
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
    update_settings(tmp_path, HID, lambda st: st.model_copy(update={"schedule": Schedule.WEEKLY}))
    key, url = "abcdef0123456789", "https://spokeo.example.test/p/1"
    long_ago = datetime.now(UTC) - timedelta(days=45)
    ledger = Ledger(tmp_path, HID)
    ledger.queue(LetterKind.DIRECT, "parent-1", "spokeo", key, url, long_ago)
    first = RemovalAction(
        household_id=HID,
        person_id="parent-1",
        broker_id="spokeo",
        listing_key=key,
        channel=Channel.EMAIL,
        legal_basis=LegalBasis.VOLUNTARY,
        to="privacy@spokeo.example.test",
        subject="s",
        body="b",
        letter=LetterKind.DIRECT,
        listing_url=url,
    )
    ledger.finish(ledger.reserve(first, long_ago), SendOutcome.SENT, long_ago)
    ledger.mark_inbox_read(datetime.now(UTC))
    transport = RecordingTransport()
    monkeypatch.setattr(cli, "smtp_from_settings", lambda s, h: transport)
    assert (
        _scheduled(
            tmp_path,
            "--catalog",
            str(FIXTURES / "catalog.yaml"),
        )
        == 2
    )
    out = capsys.readouterr().out
    assert "letters: starting (cycle failed)" in out and "done by the cycle" not in out
    assert "sent 1" in out and len(transport.sent) == 1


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


def test_a_scheduled_cycle_steps_aside_while_dbr_run_holds_the_lock(tmp_path, capsys):
    _write(tmp_path, schedule=Schedule.WEEKLY, last_cycle_started_at=NOW - timedelta(days=8))
    lock = cli.cycle_lock_path(tmp_path, HID)
    lock.parent.mkdir(parents=True)
    lock.write_text("held by dbr run")
    assert _scheduled(tmp_path, *FIXTURE_CYCLE) == 0
    assert "another cycle is running" in capsys.readouterr().out
    assert lock.read_text() == "held by dbr run"
