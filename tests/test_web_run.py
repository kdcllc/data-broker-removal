"""The web UI's Run page: the schedule form and the two buttons that start a job. Offline:
a recording job starter and a fixed clock; Azure is never reached."""

from __future__ import annotations

import html
import logging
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
from dbr.jobs import (  # noqa: E402
    API_VERSION,
    AzureJobStarter,
    JobStartError,
    JobTargets,
    RecordingJobStarter,
    is_job_id,
)
from dbr.web.app import create_app  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402

from .conftest import EXAMPLE, FIXTURES  # noqa: E402

HID = "example-family"
OWNER = "owner-object-id"
SECRET = "s" * 40
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret=SECRET)
LOCAL = WebSettings(auth=AuthMode.LOCAL, secret=SECRET)
SUB = "0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0"  # fabricated
CYCLE_ID = f"/subscriptions/{SUB}/resourceGroups/rg-test-aca/providers/Microsoft.App/jobs/caj-test"
INBOX_ID = (
    f"/subscriptions/{SUB}/resourceGroups/rg-test-aca/providers/Microsoft.App/jobs/caj-test-inbox"
)
TARGETS = JobTargets.from_env({"DBR_CYCLE_JOB_ID": CYCLE_ID, "DBR_INBOX_JOB_ID": INBOX_ID})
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


def _client(data_dir, *, starter=None, targets=TARGETS, web=ENTRA, clock=None, sending=False):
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
        job_starter=starter,
        job_targets=targets,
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
    c = _client(data_dir, starter=RecordingJobStarter())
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
    assert "Start a cycle now" in page and "Read the inbox now" in page
    # What each choice means, in plain words.
    assert "at least 7 days (UTC dates) after the last cycle" in page
    assert "at least 30 days (UTC dates) after the last cycle" in page
    # The job IDs (they hold the subscription ID) are never shown.
    assert SUB not in page and "caj-test" not in page


def test_run_page_shows_sending_on_but_offers_no_way_to_change_it(data_dir):
    page = _client(data_dir, sending=True).get("/run").text
    assert "Sending is ON" in page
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
    c = _client(data_dir, web=LOCAL, targets=JobTargets.from_env({}))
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
    starter = RecordingJobStarter()
    c = _client(data_dir, starter=starter)
    c.get("/run")
    for token in (None, "forged"):
        data = {"schedule": "weekly"} | ({"csrf_token": token} if token else {})
        assert c.post(path, data=data).status_code == 403
    assert starter.calls == []
    assert not settings_path(data_dir, HID).exists()


# --- run now -----------------------------------------------------------------------------


def test_start_a_cycle_starts_exactly_the_cycle_job_and_records_the_request(data_dir):
    starter = RecordingJobStarter()
    c = _client(data_dir, starter=starter)
    # Extra fields are ignored: nothing typed on the page reaches a job.
    data = {
        "csrf_token": _token(c),
        "job_id": INBOX_ID,
        "args": "run --searcher browser",
        "command": "sh",
    }
    r = c.post("/run/cycle", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/run?started=cycle"
    assert starter.calls == [CYCLE_ID]
    stored = _stored(data_dir)
    assert stored.run_requested_at == NOW and stored.request_pending(NOW)
    page = c.get("/run?started=cycle").text
    assert "The cycle job was started" in page and "has not started yet" in page


def test_read_the_inbox_starts_exactly_the_inbox_job(data_dir):
    starter = RecordingJobStarter()
    c = _client(data_dir, starter=starter)
    r = c.post("/run/inbox", data={"csrf_token": _token(c)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/run?started=inbox"
    assert starter.calls == [INBOX_ID]
    stored = _stored(data_dir)
    assert stored.last_inbox_started_at == NOW and stored.run_requested_at is None


def test_each_job_starts_at_most_once_in_ten_minutes(data_dir):
    starter = RecordingJobStarter()
    clock = Clock()
    c = _client(data_dir, starter=starter, clock=clock)
    token = _token(c)
    assert c.post("/run/cycle", data={"csrf_token": token}, follow_redirects=False).is_redirect
    clock.now = NOW + timedelta(minutes=9, seconds=59)
    r = c.post("/run/cycle", data={"csrf_token": token})
    assert r.status_code == 429
    assert "less than 10 minutes ago (2026-12-15 18:30 UTC)" in _errors(r.text)
    # The other button has its own limit.
    assert c.post("/run/inbox", data={"csrf_token": token}, follow_redirects=False).is_redirect
    clock.now = NOW + timedelta(minutes=10)
    assert c.post("/run/cycle", data={"csrf_token": token}, follow_redirects=False).is_redirect
    assert starter.calls == [CYCLE_ID, INBOX_ID, CYCLE_ID]


def test_a_scheduled_cycle_that_just_started_also_counts(data_dir):
    starter = RecordingJobStarter()
    _write(data_dir, last_cycle_started_at=NOW - timedelta(minutes=2))
    c = _client(data_dir, starter=starter)
    assert c.post("/run/cycle", data={"csrf_token": _token(c)}).status_code == 429
    assert starter.calls == []


@pytest.mark.parametrize(
    ("error", "shown", "hint"),
    [
        (JobStartError("HTTP 403", "a fixed hint of ours"), "HTTP 403", "a fixed hint of ours"),
        (JobStartError("ClientAuthenticationError"), "ClientAuthenticationError", None),
        (RuntimeError("secret text from the service /subscriptions/x"), "RuntimeError", None),
    ],
)
def test_a_failed_start_shows_the_class_only_and_undoes_the_record(
    data_dir, caplog, error, shown, hint
):
    caplog.set_level(logging.DEBUG)
    starter = RecordingJobStarter(fail=error)
    c = _client(data_dir, starter=starter)
    for path in ("/run/cycle", "/run/inbox"):
        r = c.post(path, data={"csrf_token": _token(c)})
        assert r.status_code == 502
        errors = _errors(r.text)
        assert f"could not be started ({shown})" in errors and "Nothing was started" in errors
        if hint:
            assert hint in errors
        assert "secret text" not in r.text and "/subscriptions" not in r.text
    stored = _stored(data_dir)
    # Undone, so a retry is not held back and no cycle waits for a job that never ran.
    assert stored.run_requested_at is None and stored.last_inbox_started_at is None
    assert "secret text" not in caplog.text and SUB not in caplog.text


def test_local_mode_refuses_to_start_a_job(data_dir):
    starter = RecordingJobStarter()
    c = _client(data_dir, starter=starter, web=LOCAL)
    page = c.get("/run").text
    assert "works only on Azure" in page and "uv run dbr scheduled" in page
    assert 'action="/run/cycle"' not in page
    for path in ("/run/cycle", "/run/inbox"):
        r = c.post(path, data={"csrf_token": _token(c)})
        assert r.status_code == 409 and "Nothing was started" in _errors(r.text)
    assert starter.calls == []
    assert not settings_path(data_dir, HID).exists()


@pytest.mark.parametrize(
    ("env", "missing"),
    [
        ({}, ["DBR_CYCLE_JOB_ID is not set", "DBR_INBOX_JOB_ID is not set"]),
        ({"DBR_CYCLE_JOB_ID": CYCLE_ID}, ["DBR_INBOX_JOB_ID is not set"]),
        (
            {"DBR_CYCLE_JOB_ID": CYCLE_ID, "DBR_INBOX_JOB_ID": "https://example.test/x"},
            ["DBR_INBOX_JOB_ID is not a Container Apps job's resource ID"],
        ),
        (
            {"DBR_CYCLE_JOB_ID": CYCLE_ID, "DBR_INBOX_JOB_ID": CYCLE_ID},
            ["name the same job"],
        ),
    ],
)
def test_without_the_job_ids_nothing_starts_and_the_page_names_the_variables(
    data_dir, env, missing
):
    starter = RecordingJobStarter()
    c = _client(data_dir, starter=starter, targets=JobTargets.from_env(env))
    page = html.unescape(c.get("/run").text)
    for text in missing:
        assert text in page
    assert "example.test/x" not in page and SUB not in page
    r = c.post("/run/cycle", data={"csrf_token": _token(c)})
    assert r.status_code == 409
    assert starter.calls == []


def test_without_a_household_nothing_starts(data_dir):
    starter = RecordingJobStarter()
    c = _client(data_dir, starter=starter)
    token = _token(c)
    (data_dir / "household.yaml").unlink()
    r = c.post("/run/cycle", data={"csrf_token": token})
    assert r.status_code == 409 and starter.calls == []


def test_entra_mode_without_a_starter_builds_the_azure_one(data_dir, monkeypatch):
    built = []

    class FakeAzure:
        def __init__(self, client_id=None):
            built.append(client_id)

        def start(self, job_id):
            raise AssertionError("not called")

    monkeypatch.setenv("AZURE_CLIENT_ID", "web-identity-client-id")
    monkeypatch.setattr("dbr.web.app.AzureJobStarter", FakeAzure)
    _client(data_dir)
    assert built == ["web-identity-client-id"]
    built.clear()
    _client(data_dir, web=LOCAL)  # never on this computer
    _client(data_dir, targets=JobTargets.from_env({}))  # nor without both jobs
    assert built == []


# --- dbr.jobs ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (CYCLE_ID, True),
        (CYCLE_ID.replace("resourceGroups", "resourcegroups"), True),
        (CYCLE_ID + "/start", False),
        (CYCLE_ID + "?api-version=1", False),
        (CYCLE_ID.replace("Microsoft.App/jobs", "Microsoft.App/containerApps"), False),
        ("https://management.azure.com" + CYCLE_ID, False),
        (CYCLE_ID.replace(SUB, "not-a-guid"), False),
        ("", False),
    ],
)
def test_only_a_job_resource_id_is_accepted(value, ok):
    assert is_job_id(value) is ok


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status_code = status


class FakePipeline:
    def __init__(self, status=202, fail: Exception | None = None) -> None:
        self.status, self.fail = status, fail
        self.requests: list = []

    def send_request(self, request, **kwargs):
        self.requests.append((request, kwargs))
        if self.fail:
            raise self.fail
        return FakeResponse(self.status)


def _azure(pipeline) -> AzureJobStarter:
    starter = AzureJobStarter.__new__(AzureJobStarter)
    starter._client = pipeline
    return starter


def test_azure_starter_posts_to_the_job_with_no_body():
    pytest.importorskip("azure.core")
    pipeline = FakePipeline()
    _azure(pipeline).start(CYCLE_ID)
    [(request, kwargs)] = pipeline.requests
    assert request.method == "POST"
    assert request.url == (
        f"https://management.azure.com{CYCLE_ID}/start?api-version={API_VERSION}"
    )
    assert API_VERSION == "2024-03-01"
    assert not request.content  # no template override: the job runs as configured
    assert kwargs["connection_timeout"] == 10


@pytest.mark.parametrize(
    ("pipeline", "kind", "hinted"),
    [
        (FakePipeline(status=403), "HTTP 403", True),
        (FakePipeline(status=404), "HTTP 404", True),
        (FakePipeline(status=500), "HTTP 500", False),
        (FakePipeline(fail=ConnectionError("text from the service")), "ConnectionError", False),
    ],
)
def test_azure_starter_errors_keep_the_class_or_status_only(pipeline, kind, hinted):
    pytest.importorskip("azure.core")
    with pytest.raises(JobStartError) as err:
        _azure(pipeline).start(CYCLE_ID)
    assert err.value.kind == kind and (err.value.hint is not None) is hinted
    assert "text from the service" not in str(err.value)
    assert err.value.__context__ is None


def test_azure_starter_refuses_anything_but_a_job_id():
    pytest.importorskip("azure.core")
    pipeline = FakePipeline()
    with pytest.raises(JobStartError):
        _azure(pipeline).start("https://example.test/steal-the-token")
    assert pipeline.requests == []


def test_azure_starter_builds_offline_without_logging_or_redirect_policies():
    pytest.importorskip("azure.identity")
    starter = AzureJobStarter("00000000-0000-0000-0000-000000000000")
    names = {type(p).__name__ for p in starter._client._pipeline._impl_policies}
    assert "BearerTokenCredentialPolicy" in names
    assert not names & {"RedirectPolicy", "HttpLoggingPolicy", "NetworkTraceLoggingPolicy"}
