"""The owner's path end to end on fictional data, plus gap tests for capture and re-scan.

Capture (fake fetcher) -> skeleton safety -> verify -> a bundle-shaped flows file -> three
saved-page cycles (found, not due at +10 days, fetched again at +46 days). No network;
everything is written under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dbr import cli
from dbr.cli import main
from dbr.evidence import EvidenceLog
from dbr.models import Broker
from dbr.profiles import load_household
from dbr.search import FetchedPage, SavedPageFetcher, load_flows, load_skipped
from dbr.search import capture as capture_mod
from dbr.search.capture import (
    CaptureStatus,
    capture,
    capture_dir,
    latest_capture,
    mask_link,
    mask_location,
)
from dbr.search.rescan import RescanPolicy

from .conftest import EXAMPLE, FIXTURES, NAMES
from .test_cli_flow import Stdin, argv

HID = "example-family"
BROKER_ID = "peoplefinder-example"
CATALOG = FIXTURES / "search_catalog.yaml"
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
PAGE = (FIXTURES / "pages" / "peoplefinder.example.test.html").read_text(encoding="utf-8")
PERSONAL = ["Avery", "Example", "Springfield", "Riverton", "555-0100", "avery@example.test"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("DBR_SENDING_ENABLED", "AZURE_OPENAI_ENDPOINT", "DBR_HOUSEHOLD_FILE"):
        monkeypatch.delenv(name, raising=False)


def repo_state() -> set[str]:
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return set(out.splitlines())


class Pages:
    """A fetcher that serves one canned page and counts its loads."""

    def __init__(self, html=PAGE, status=200):
        self.page = FetchedPage("https://peoplefinder.example.test/s", status, html)
        self.urls: list[str] = []

    async def fetch(self, url, domain=None):
        self.urls.append(url)
        return FetchedPage(url, self.page.status, self.page.html)


def set_clock(monkeypatch, when: datetime) -> None:
    """Evidence `at` comes from dbr.evidence.utcnow; the cycle's `now` from dbr.cli.utcnow."""
    monkeypatch.setattr("dbr.evidence.utcnow", lambda: when)
    monkeypatch.setattr(cli, "utcnow", lambda: when)


def evidence(data_dir: Path) -> list[dict]:
    return EvidenceLog(data_dir, HID).read()


# ------------------------------------------------------------------ end to end


def test_owner_path_capture_verify_bundle_then_rescan_cycles(tmp_path, capsys, monkeypatch):
    before = repo_state()
    data = tmp_path / "data"
    data.mkdir()
    household = load_household(EXAMPLE)
    person = next(m for m in household.members if m.id == "parent-1")
    brokers = {b.id: b for b in cli.load_catalog(CATALOG)}
    flows = load_flows(FIXTURES / "search_flows.yaml", list(brokers.values()))
    flow = flows[BROKER_ID]

    # 1. capture, one page load, saved outside any repo path
    fetcher = Pages()
    result = asyncio.run(capture(fetcher, flow, brokers[BROKER_ID], person, HID, data, T0))
    assert result.status is CaptureStatus.SAVED and len(fetcher.urls) == 1
    folder = capture_dir(data, HID, BROKER_ID)
    assert result.page_path.parent == folder and folder.is_relative_to(tmp_path)
    assert latest_capture(data, HID, BROKER_ID) == result.page_path

    # 2. skeleton safety: structure kept, nothing personal survives
    skeleton = result.skeleton_path.read_text(encoding="utf-8")
    assert skeleton.count("result-card") == 3
    assert not any(tok.lower() in skeleton.lower() for tok in PERSONAL)
    assert 'href="x"' in skeleton or "/p/" not in skeleton

    # 3. verify: masked rows, exit 0, no fetch and no personal text
    def boom(*a, **kw):
        raise AssertionError("verify must not fetch")

    monkeypatch.setattr(cli, "_start_fetcher", boom)
    monkeypatch.setattr(cli, "capture", boom)
    assert main(argv(data, "verify")) == 0
    out = capsys.readouterr().out
    assert "cards 3" in out and "A**** E******" in out and "· match" in out
    assert not any(n in out for n in NAMES)

    # 4. a bundle-shaped flows file: the verified flow plus a skipped broker
    bundle = tmp_path / "bundle.yaml"
    bundle.write_text(
        (FIXTURES / "search_flows.yaml").read_text(encoding="utf-8")
        + "skipped:\n  - broker_id: noflow-example\n    reason: captcha\n"
        + "    checked: 2026-02-27\n    note: results sit behind a bot check\n",
        encoding="utf-8",
    )
    assert set(load_flows(bundle, list(brokers.values()))) == set(flows)
    assert set(load_skipped(bundle, list(brokers.values()))) == {"noflow-example"}

    # 5. three saved-page cycles
    pages = tmp_path / "pages"
    pages.mkdir()
    # One clean card: an unsure second card would be rechecked, which is due again at once.
    one_card = PAGE.split('<div class="result-card">')
    clean = one_card[0] + '<div class="result-card">' + one_card[1].split("</div>")[0]
    clean += "</div></body></html>"
    (pages / "peoplefinder.example.test.html").write_text(clean, encoding="utf-8")
    loads: list[str] = []
    real_fetch = SavedPageFetcher.fetch

    async def counting(self, url, domain=None):
        if "peoplefinder.example.test" in url:
            loads.append(url)
        return await real_fetch(self, url, domain)

    monkeypatch.setattr(SavedPageFetcher, "fetch", counting)
    run_args = [
        "run", "--household", str(EXAMPLE), "--catalog", str(CATALOG),
        "--searcher", "saved", "--pages", str(pages), "--flows", str(bundle),
        "--data-dir", str(data),
    ]  # fmt: skip

    set_clock(monkeypatch, T0)
    assert main(run_args) == 0
    first_loads = len(loads)
    lines = evidence(data)
    searched = {
        (x["person_id"], x["broker_id"]): x["status"] for x in lines if x["step"] == "search"
    }
    assert searched[("parent-1", BROKER_ID)] == "found"
    assert first_loads == 2 and all(x["at"] == T0.isoformat() for x in lines)

    later = T0 + timedelta(days=10)
    set_clock(monkeypatch, later)
    assert main(run_args) == 0
    assert len(loads) == first_loads  # not fetched again
    rescans = [x for x in evidence(data) if x["step"] == "rescan"]
    assert rescans[-1]["at"] == later.isoformat() and rescans[-1]["not_due"] == 2
    new = [
        x
        for x in evidence(data)
        if x["at"] == later.isoformat() and x["step"] == "search" and x["broker_id"] == BROKER_ID
    ]
    assert new == []  # no search line for a pair that was not due

    much_later = T0 + timedelta(days=46)
    set_clock(monkeypatch, much_later)
    assert main(run_args) == 0
    assert len(loads) == first_loads * 2  # both pairs fetched again (gap is at most 45 days)
    again = [
        x
        for x in evidence(data)
        if x["at"] == much_later.isoformat()
        and x["step"] == "search"
        and x["broker_id"] == BROKER_ID
    ]
    assert len(again) == 2

    # 6. nothing was created inside the repo tree
    assert repo_state() == before
    assert all(p.is_relative_to(tmp_path) for p in (result.page_path, result.skeleton_path))
    assert not any(n in capsys.readouterr().out for n in NAMES)


# ------------------------------------------------------------------ CLI gaps


@pytest.fixture
def fake_capture(monkeypatch):
    calls = {"capture": 0, "fetcher": 0}

    async def start(stack):
        calls["fetcher"] += 1
        return object()

    async def cap(*a, **kw):
        calls["capture"] += 1
        raise AssertionError("must not load")

    monkeypatch.setattr(cli, "_start_fetcher", start)
    monkeypatch.setattr(cli, "capture", cap)
    return calls


def test_capture_with_a_typed_y_loads_nothing_and_exits_1(
    tmp_path, capsys, monkeypatch, fake_capture
):
    monkeypatch.setattr("sys.stdin", Stdin("y\n", True))
    assert main(argv(tmp_path)) == 1
    assert "nothing loaded" in capsys.readouterr().out
    assert fake_capture == {"capture": 0, "fetcher": 0}
    assert not (tmp_path / "captures").exists()


def test_verify_on_cards_plus_a_block_marker_exits_1_with_the_block_reason(
    tmp_path, capsys, monkeypatch
):
    page = PAGE.replace("</body>", "<p>Please verify you are human</p></body>")
    folder = capture_dir(tmp_path, HID, BROKER_ID)
    folder.mkdir(parents=True)
    (folder / "20260101T000000Z.html").write_text(page, encoding="utf-8")

    def boom(*a, **kw):
        raise AssertionError("verify must not fetch")

    monkeypatch.setattr(cli, "_start_fetcher", boom)
    assert main(argv(tmp_path, "verify")) == 1
    out = capsys.readouterr().out
    assert "cards 3" in out and "looks like a block page" in out
    assert not any(n in out for n in NAMES)


# ------------------------------------------------------------------ capture gaps

BROKER = Broker(
    id=BROKER_ID, name="PeopleFinder", domain="peoplefinder.example.test", kind="people_search"
)


def _setup():
    household = load_household(EXAMPLE)
    person = next(m for m in household.members if m.id == "parent-1")
    flow = load_flows(FIXTURES / "search_flows.yaml")[BROKER_ID]
    return flow, person


async def test_a_failed_write_midway_removes_what_was_written(tmp_path, monkeypatch):
    flow, person = _setup()
    real = capture_mod._write_private
    done: list[Path] = []

    def flaky(path, text):
        if done:
            raise OSError("disk full")
        real(path, text)
        done.append(path)

    monkeypatch.setattr(capture_mod, "_write_private", flaky)
    result = await capture(Pages(), flow, BROKER, person, HID, tmp_path, T0)
    assert result.status is CaptureStatus.ERROR and result.page_path is None
    assert len(done) == 1 and not done[0].exists()
    assert list(capture_dir(tmp_path, HID, BROKER_ID).iterdir()) == []


async def test_a_failure_opening_the_file_handle_leaves_no_file_and_no_leak(tmp_path, monkeypatch):
    flow, person = _setup()
    closed: list[int] = []
    real_close = capture_mod.os.close

    def no_handle(fd, *a, **kw):
        raise OSError("no handle")

    def tracking_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(capture_mod.os, "fdopen", no_handle)
    monkeypatch.setattr(capture_mod.os, "close", tracking_close)
    result = await capture(Pages(), flow, BROKER, person, HID, tmp_path, T0)
    assert result.status is CaptureStatus.ERROR
    assert len(closed) == 1  # the raw descriptor was closed, not leaked
    assert list(capture_dir(tmp_path, HID, BROKER_ID).iterdir()) == []


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Raleigh", "R******"),  # no state at the end: every word masked
        ("NC", "N*"),  # a state alone: nothing before it to keep
        ("Raleigh, nc", "R****** NC"),
    ],
)
def test_mask_location_edge_forms(text, shown):
    assert mask_location(text) == shown


def test_mask_link_with_an_unparseable_url_is_a_dash():
    flow, _ = _setup()
    assert mask_link("http://[broken", flow) == "-"
    assert mask_link("/p/x", flow) == f"https://{flow.host}/…"


# ------------------------------------------------------------------ re-scan gap


def test_from_evidence_ignores_lines_that_are_not_mappings():
    good = {
        "at": T0.isoformat(),
        "household_id": HID,
        "step": "search",
        "person_id": "parent-1",
        "broker_id": BROKER_ID,
        "status": "found",
    }
    lines = [None, "garbage", 7, ["x"], good]
    policy = RescanPolicy.from_evidence(lines, HID, T0 + timedelta(days=1))
    assert policy.last_loaded == {("parent-1", BROKER_ID): T0}
    assert policy.due("parent-1", BROKER_ID) is False
    assert policy.due("parent-2", BROKER_ID) is True


def test_json_evidence_with_null_fields_is_ignored(tmp_path):
    lines = [json.loads(x) for x in ('{"at": null}', '{"household_id": "example-family"}')]
    policy = RescanPolicy.from_evidence(lines, HID, T0)
    assert policy.last_loaded == {}
