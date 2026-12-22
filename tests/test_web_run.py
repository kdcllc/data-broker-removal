"""The web UI's Run page: the schedule form and the two buttons that write a request into
the settings file (the main job's check honours it). Offline, with a fixed clock; the
page starts no job and reaches no Azure API."""

from __future__ import annotations

import re
import shutil
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr.config import Settings  # noqa: E402
from dbr.household_settings import (  # noqa: E402
    HouseholdSettings,
    Schedule,
    dump_settings,
    load_settings,
    settings_path,
)
from dbr.web.app import create_app  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402

from .conftest import EXAMPLE, FIXTURES, household_switch_on  # noqa: E402

HID = "example-family"
OWNER = "owner-object-id"
SECRET = "s" * 40
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret=SECRET)
LOCAL = WebSettings(auth=AuthMode.LOCAL, secret=SECRET)
NOW = datetime(2026, 12, 15, 18, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    shutil.copy(EXAMPLE, d / "household.yaml")
    return d


def _client(data_dir, *, web=ENTRA, clock=None, sending=False):
    settings = Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=sending,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )
    app = create_app(
        settings,
        web,
        catalog=FIXTURES / "search_catalog.yaml",
        flows=FIXTURES / "search_flows.yaml",
        clock=clock or Clock(),
    )
    if web is LOCAL:
        return TestClient(app, base_url="http://127.0.0.1:8000")
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _fields(html: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html))


def _errors(html: str) -> str:
    found = re.search(r'<div class="errors".*?</div>', html, re.S)
    return found.group(0) if found else ""


def _token(c) -> str:
    return _fields(c.get("/run").text)["csrf_token"]


def _stored(data_dir) -> HouseholdSettings:
    return load_settings(data_dir, HID)


def _write(data_dir, **fields) -> None:
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_settings(HouseholdSettings(household_id=HID, **fields)))


# --- the page --------------------------------------------------------------------------


def test_run_page_is_in_the_nav_and_shows_the_state(data_dir):
    c = _client(data_dir)
    assert '<a href="/run"' in c.get("/").text
    _write(
        data_dir,
        schedule=Schedule.WEEKLY,
        last_cycle_started_at=datetime(2026, 12, 10, 13, 0, 4, tzinfo=UTC),
        last_inbox_started_at=datetime(2026, 12, 15, 13, 0, 4, tzinfo=UTC),
    )
    page = c.get("/run").text
    assert "Sending is off" in page
    assert "2026-12-10 13:00 UTC" in page and "2026-12-15 13:00 UTC" in page
    assert "on or after 2026-12-17" in page
    assert re.search(r'value="weekly" checked', page)
    assert 'action="/run/cycle"' in page and 'action="/run/inbox"' in page
    assert "Start a cycle" in page and "Read the inbox" in page
    assert "Starts within 15 minutes" in page
    # What each choice means, in plain words, and that a request works when off.
    assert "at least 7 days (UTC dates) after the last cycle" in page
    assert "at least 30 days (UTC dates) after the last cycle" in page
    assert "honours a request whatever the schedule" in page


def test_run_page_shows_sending_on_and_leaves_the_switch_to_the_sending_page(data_dir):
    c = _client(data_dir, sending=True)
    assert "Sending: off (your switch off)" in c.get("/run").text
    household_switch_on(data_dir, catalog=FIXTURES / "search_catalog.yaml")
    page = c.get("/run").text
    assert "Sending is ON" in page and 'href="/sending"' in page
    for form in re.findall(r"<form.*?</form>", page, re.S):
        assert "sending" not in form.lower()


def test_without_flows_the_page_says_a_cycle_visits_no_broker(data_dir, tmp_path):
    empty = tmp_path / "flows.yaml"
    empty.write_text("flows: []\n")
    settings = Settings(data_dir, data_dir / "household.yaml", False, None, None)
    app = create_app(settings, LOCAL, catalog=FIXTURES / "search_catalog.yaml", flows=empty)
    page = TestClient(app, base_url="http://127.0.0.1:8000").get("/run").text
    assert "a cycle visits no broker site" in page


# --- the schedule form -----------------------------------------------------------------


@pytest.mark.parametrize("choice", ["weekly", "monthly", "off"])
def test_schedule_is_saved_and_only_the_schedule_changes(data_dir, choice):
    last = NOW - timedelta(days=3)
    _write(data_dir, schedule=Schedule.MONTHLY if choice == "off" else Schedule.OFF)
    _write(data_dir, schedule=_stored(data_dir).schedule, last_cycle_started_at=last)
    c = _client(data_dir)
    form = {**_fields(c.get("/run").text), "schedule": choice, "last_cycle_started_at": ""}
    r = c.post("/run/schedule", data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/run?saved=1"
    stored = _stored(data_dir)
    assert stored.schedule == choice and stored.last_cycle_started_at == last
    assert "Saved." in c.get("/run?saved=1").text
    assert list((data_dir / "backups").glob("settings-*.yaml"))  # the previous version


def test_schedule_works_locally_too(data_dir):
    c = _client(data_dir, web=LOCAL)
    form = {**_fields(c.get("/run").text), "schedule": "weekly"}
    assert c.post("/run/schedule", data=form, follow_redirects=False).status_code == 303
    assert _stored(data_dir).schedule is Schedule.WEEKLY


@pytest.mark.parametrize("value", ["hourly", "", "WEEKLY", "weekly; rm -rf /"])
def test_an_unknown_schedule_is_refused_without_echoing_it(data_dir, value):
    c = _client(data_dir)
    form = {**_fields(c.get("/run").text), "schedule": value}
    r = c.post("/run/schedule", data=form)
    assert r.status_code == 400
    assert "choose off, weekly or monthly" in _errors(r.text)
    assert "hourly" not in r.text and "rm -rf" not in r.text
    assert not settings_path(data_dir, HID).exists()


def test_a_stale_schedule_form_is_refused_but_job_times_do_not_make_it_stale(data_dir):
    c = _client(data_dir)
    form = {**_fields(c.get("/run").text), "schedule": "weekly"}
    # The job records a start time meanwhile: the owner's form is still current.
    _write(data_dir, last_inbox_started_at=NOW)
    assert c.post("/run/schedule", data=form, follow_redirects=False).status_code == 303
    # Someone else changes the schedule meanwhile: refused, nothing saved.
    old = {**_fields(c.get("/run").text), "schedule": "monthly"}
    _write(data_dir, schedule=Schedule.OFF, last_inbox_started_at=NOW)
    r = c.post("/run/schedule", data=old)
    assert r.status_code == 409 and "changed since this page was loaded" in _errors(r.text)
    assert _stored(data_dir).schedule is Schedule.OFF


@pytest.mark.parametrize("path", ["/run/schedule", "/run/cycle", "/run/inbox"])
def test_every_run_form_needs_the_csrf_token(data_dir, path):
    c = _client(data_dir)
    c.get("/run")
    for token in (None, "forged"):
        data = {"schedule": "weekly"} | ({"csrf_token": token} if token else {})
        assert c.post(path, data=data).status_code == 403
    assert not settings_path(data_dir, HID).exists()


# --- requests -----------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "field"), [("/run/cycle", "run"), ("/run/inbox", "inbox")])
def test_a_button_writes_only_its_request_and_ignores_typed_fields(data_dir, path, field):
    _write(data_dir, schedule=Schedule.WEEKLY)
    before = _stored(data_dir)
    c = _client(data_dir)
    # Extra fields are ignored: nothing typed on the page is read or stored.
    data = {
        "csrf_token": _token(c),
        "job_id": "/subscriptions/x/jobs/y",
        "args": "run --searcher browser",
        "command": "sh",
        "schedule": "monthly",
        "run_requested_at": "2030-01-01T00:00:00Z",
    }
    r = c.post(path, data=data, follow_redirects=False)
    which = path.rsplit("/", 1)[1]
    assert r.status_code == 303 and r.headers["location"] == f"/run?requested={which}"
    stored = _stored(data_dir)
    assert getattr(stored, f"{field}_requested_at") == NOW
    other = "inbox" if field == "run" else "run"
    assert getattr(stored, f"{other}_requested_at") is None
    # Nothing else changed: no start time, no schedule, nothing typed.
    assert stored.model_dump(exclude={f"{field}_requested_at"}) == before.model_dump(
        exclude={f"{field}_requested_at"}
    )
    raw = settings_path(data_dir, HID).read_text()
    for typed in ("subscriptions", "searcher", "sh\n", "2030"):
        assert typed not in raw
    assert list((data_dir / "backups").glob("settings-*.yaml"))  # the previous version


def test_the_page_says_when_it_starts_and_shows_a_waiting_request(data_dir):
    c = _client(data_dir)
    r = c.post("/run/cycle", data={"csrf_token": _token(c)})
    page = r.text
    assert "A cycle was requested. It starts within 15 minutes" in page
    assert "Cycle: requested at 2026-12-15 18:30 UTC, waiting for the next check." in page
    assert "Inbox read: requested" not in page


def test_a_request_too_old_to_honour_is_shown_as_dropped_next(data_dir):
    _write(data_dir, inbox_requested_at=NOW - timedelta(hours=3))
    page = _client(data_dir).get("/run").text
    assert "Inbox read: requested at 2026-12-15 15:30 UTC, more than 2 hours ago" in page
    assert "the next check drops it" in page


def test_each_button_requests_at_most_once_in_ten_minutes(data_dir):
    clock = Clock()
    c = _client(data_dir, clock=clock)
    token = _token(c)
    assert c.post("/run/cycle", data={"csrf_token": token}, follow_redirects=False).is_redirect
    clock.now = NOW + timedelta(minutes=9, seconds=59)
    r = c.post("/run/cycle", data={"csrf_token": token})
    assert r.status_code == 429
    assert "less than 10 minutes ago (2026-12-15 18:30 UTC)" in _errors(r.text)
    assert _stored(data_dir).run_requested_at == NOW  # unchanged
    # The other button has its own limit.
    assert c.post("/run/inbox", data={"csrf_token": token}, follow_redirects=False).is_redirect
    assert _stored(data_dir).inbox_requested_at == clock.now


def test_a_waiting_request_is_not_rewritten(data_dir):
    clock = Clock()
    c = _client(data_dir, clock=clock)
    token = _token(c)
    assert c.post("/run/cycle", data={"csrf_token": token}, follow_redirects=False).is_redirect
    clock.now = NOW + timedelta(minutes=11)
    r = c.post("/run/cycle", data={"csrf_token": token})
    assert r.status_code == 409
    assert "already requested at 2026-12-15 18:30 UTC" in _errors(r.text)
    assert _stored(data_dir).run_requested_at == NOW
    # Once it is too old to honour, a new request replaces it.
    clock.now = NOW + timedelta(hours=2, minutes=1)
    assert c.post("/run/cycle", data={"csrf_token": token}, follow_redirects=False).is_redirect
    assert _stored(data_dir).run_requested_at == clock.now


@pytest.mark.parametrize(
    ("path", "field"),
    [("/run/cycle", "last_cycle_started_at"), ("/run/inbox", "last_inbox_started_at")],
)
def test_work_that_just_started_also_counts(data_dir, path, field):
    _write(data_dir, **{field: NOW - timedelta(minutes=2)})
    c = _client(data_dir)
    assert c.post(path, data={"csrf_token": _token(c)}).status_code == 429
    stored = _stored(data_dir)
    assert stored.run_requested_at is None and stored.inbox_requested_at is None


def test_requests_work_locally_and_say_how_to_honour_them(data_dir):
    c = _client(data_dir, web=LOCAL)
    page = c.get("/run").text
    assert "uv run dbr scheduled" in page
    r = c.post("/run/inbox", data={"csrf_token": _token(c)}, follow_redirects=False)
    assert r.status_code == 303
    assert _stored(data_dir).inbox_requested_at == NOW


def test_a_request_that_cannot_be_written_says_so_without_the_path(data_dir, monkeypatch):
    c = _client(data_dir)
    token = _token(c)

    def refuse(*args, **kwargs):
        raise PermissionError(str(data_dir / "settings" / f"{HID}.yaml"))

    monkeypatch.setattr("dbr.web.app.update_settings", refuse)
    r = c.post("/run/cycle", data={"csrf_token": token})
    assert r.status_code == 500
    assert "could not be written (PermissionError). Nothing was requested." in _errors(r.text)
    assert str(data_dir) not in r.text


def test_an_invalid_settings_file_refuses_a_request(data_dir):
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True)
    path.write_text("schedule: hourly\n")
    c = _client(data_dir)
    r = c.post("/run/cycle", data={"csrf_token": _token(c)})
    assert r.status_code == 409 and "Nothing was requested" in _errors(r.text)
    assert "hourly" not in r.text
    assert path.read_text() == "schedule: hourly\n"


def test_without_a_household_nothing_is_requested(data_dir):
    c = _client(data_dir)
    token = _token(c)
    (data_dir / "household.yaml").unlink()
    r = c.post("/run/cycle", data={"csrf_token": token})
    assert r.status_code == 409
    assert not settings_path(data_dir, HID).exists()


def test_the_web_ui_has_no_way_to_start_a_job(data_dir):
    """No job starter, no job IDs, no Azure management call anywhere in the web UI."""
    import inspect

    import dbr.web.app as app_module

    source = inspect.getsource(app_module)
    for word in ("management.azure.com", "JobStart", "jobs/", "DBR_CYCLE_JOB_ID"):
        assert word not in source
    for name in ("job_starter", "job_targets"):
        assert name not in inspect.signature(create_app).parameters
    with pytest.raises(ModuleNotFoundError):
        __import__("dbr.jobs")


def test_the_page_shows_how_each_last_run_ended(data_dir):
    started = NOW - timedelta(hours=3)
    _write(
        data_dir,
        last_cycle_started_at=started,
        last_cycle_finished_at=started + timedelta(minutes=12),
        last_cycle_exit=0,
        last_inbox_started_at=NOW - timedelta(minutes=4),
    )
    page = _client(data_dir).get("/run").text
    assert (
        "started at 2026-12-15 15:30 UTC; finished at 2026-12-15 15:42 UTC, exit code 0"
    ) in page
    assert "started at 2026-12-15 18:26 UTC; not finished yet" in page


def test_a_run_with_no_end_after_the_job_timeout_did_not_finish(data_dir):
    _write(
        data_dir,
        last_cycle_started_at=NOW - timedelta(hours=1, minutes=1),
        last_inbox_started_at=NOW - timedelta(days=1),
        last_inbox_finished_at=NOW - timedelta(days=1, minutes=1),  # the previous run's
        last_inbox_exit=0,
    )
    page = _client(data_dir).get("/run").text
    assert (
        "started at 2026-12-15 17:29 UTC; did not finish (no end recorded within 60 minutes)"
        in page
    )
    assert "started at 2026-12-14 18:30 UTC; did not finish" in page
    assert "exit code" not in page


def test_times_far_ahead_of_the_clock_are_shown_as_not_valid_and_block_nothing(data_dir):
    _write(
        data_dir,
        schedule=Schedule.WEEKLY,
        run_requested_at=NOW + timedelta(days=1),
        last_cycle_started_at=NOW + timedelta(days=2),
        last_inbox_started_at=NOW + timedelta(minutes=6),
    )
    c = _client(data_dir)
    page = c.get("/run").text
    assert "Cycle: requested at 2026-12-16 18:30 UTC: not valid (ahead of this clock)" in page
    assert "started at 2026-12-17 18:30 UTC: not valid (ahead of this clock), ignored" in page
    assert "started at 2026-12-15 18:36 UTC: not valid" in page
    assert "Next scheduled cycle</dt><dd>at the next check" in page
    # A request or start in the future does not stop the buttons for ever.
    assert c.post("/run/inbox", data={"csrf_token": _token(c)}, follow_redirects=False).is_redirect
    assert c.post("/run/cycle", data={"csrf_token": _token(c)}, follow_redirects=False).is_redirect
    assert _stored(data_dir).run_requested_at == NOW


def test_weekly_and_monthly_say_the_first_cycle_starts_at_the_next_check(data_dir):
    page = _client(data_dir).get("/run").text
    assert page.count("if no cycle has run yet, the first one starts at the next check") == 2


def test_run_page_shows_the_letters_pass_and_the_daily_limit(data_dir):
    c = _client(data_dir)
    assert re.search(r"Last letters pass</dt>\s*<dd>never", c.get("/run").text)
    _write(
        data_dir,
        last_letters_started_at=datetime(2026, 12, 15, 13, 0, 4, tzinfo=UTC),
        last_letters_finished_at=datetime(2026, 12, 15, 13, 1, 4, tzinfo=UTC),
        last_letters_exit=0,
    )
    page = c.get("/run").text
    assert "Last letters pass</dt>" in page
    assert "started at 2026-12-15 13:00 UTC; finished at 2026-12-15 13:01 UTC, exit code 0" in page
    assert "At most 10 letters go a day" in " ".join(page.split())
    # The letters pass has no button: the page still starts nothing.
    assert 'action="/run/letters"' not in page
    assert page.count("Last inbox read") == 1
