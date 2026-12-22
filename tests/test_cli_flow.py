"""`dbr flow capture` / `dbr flow verify` and the re-scan wiring of `dbr run`. Offline: the
fetcher and `capture` are replaced, stdin is faked, no browser starts."""

from __future__ import annotations

import io
import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from dbr import cli
from dbr.cli import main
from dbr.evidence import EvidenceLog
from dbr.models import utcnow
from dbr.search.capture import CaptureResult, CaptureStatus, capture_dir

from .conftest import EXAMPLE, FIXTURES, NAMES

HID = "example-family"
CATALOG = FIXTURES / "search_catalog.yaml"
FLOWS = FIXTURES / "search_flows.yaml"
BROKER = "peoplefinder-example"
PAGE = FIXTURES / "capture" / "results.html"


class Stdin(io.StringIO):
    def __init__(self, text: str, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("DBR_SENDING_ENABLED", "AZURE_OPENAI_ENDPOINT", "DBR_HOUSEHOLD_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Replaces the fetcher start and `capture`; records the calls."""
    calls = {"capture": 0, "fetcher": 0, "status": CaptureStatus.SAVED}

    async def start(stack):
        calls["fetcher"] += 1
        return object()

    async def fake_capture(fetcher, flow, broker, person, household_id, data_dir, now):
        calls["capture"] += 1
        calls["args"] = (flow.broker_id, broker.id, person.id, household_id)
        saved = calls["status"] is CaptureStatus.SAVED
        return CaptureResult(
            calls["status"],
            household_id,
            broker.id,
            person.id,
            page_path=tmp_path / "p.html" if saved else None,
            skeleton_path=tmp_path / "p.skeleton.html" if saved else None,
        )

    monkeypatch.setattr(cli, "_start_fetcher", start)
    monkeypatch.setattr(cli, "capture", fake_capture)
    return calls


def argv(tmp_path, verb="capture", broker=BROKER, person="parent-1", *extra):
    return [
        "flow",
        verb,
        broker,
        "--person",
        person,
        "--household",
        str(EXAMPLE),
        "--catalog",
        str(CATALOG),
        "--flows",
        str(FLOWS),
        "--data-dir",
        str(tmp_path),
        *extra,
    ]


def stdin(monkeypatch, text="yes\n", tty=True):
    monkeypatch.setattr("sys.stdin", Stdin(text, tty))


def test_capture_yes_makes_one_call_and_prints_ids_and_paths_only(
    tmp_path, capsys, monkeypatch, fake
):
    stdin(monkeypatch, "YES \n")
    code = main(argv(tmp_path))
    out = capsys.readouterr().out
    assert code == 0 and fake["capture"] == 1
    assert fake["args"] == (BROKER, BROKER, "parent-1", HID)
    assert "peoplefinder.example.test" in out and "parent-1" in out and "one page load" in out
    assert "p.html" in out and "p.skeleton.html" in out
    assert not any(n in out for n in NAMES) and "https://" not in out


def test_capture_not_yes_loads_nothing(tmp_path, capsys, monkeypatch, fake):
    stdin(monkeypatch, "no\n")
    assert main(argv(tmp_path)) == 1
    assert "nothing loaded" in capsys.readouterr().out
    assert fake["capture"] == 0 and fake["fetcher"] == 0


def test_capture_on_end_of_input_loads_nothing(tmp_path, monkeypatch, fake):
    stdin(monkeypatch, "")
    assert main(argv(tmp_path)) == 1
    assert fake["capture"] == 0


def test_capture_without_a_terminal_exits_2_and_loads_nothing(tmp_path, capsys, monkeypatch, fake):
    stdin(monkeypatch, "yes\n", tty=False)
    assert main(argv(tmp_path)) == 2
    assert "interactive terminal" in capsys.readouterr().err
    assert fake["capture"] == 0 and fake["fetcher"] == 0


def test_there_is_no_yes_flag():
    with pytest.raises(SystemExit):
        main(["flow", "capture", BROKER, "--person", "parent-1", "--yes"])


@pytest.mark.parametrize("verb", ["capture", "verify"])
@pytest.mark.parametrize(
    ("broker", "person", "word"),
    [
        ("nope-example", "parent-1", "nope-example"),
        (BROKER, "nobody", "nobody"),
        (BROKER, "child-1", "consent"),
        ("noflow-example", "parent-1", "no flow"),
    ],
)
def test_refusals_exit_2_with_one_line_and_no_fetch(
    tmp_path, capsys, monkeypatch, fake, verb, broker, person, word
):
    stdin(monkeypatch)
    assert main(argv(tmp_path, verb, broker, person)) == 2
    err = capsys.readouterr().err
    assert word in err and len(err.strip().splitlines()) == 1
    assert not any(n in err for n in NAMES)
    assert fake["capture"] == 0 and fake["fetcher"] == 0


@pytest.mark.parametrize(
    ("status", "reason", "code", "line"),
    [
        (CaptureStatus.BLOCKED, "http 403", 3, "capture: blocked (http 403)"),
        (CaptureStatus.ERROR, "http 404", 1, "capture: error (http 404)"),
    ],
)
def test_capture_prints_the_reason_and_keeps_exit_codes(
    tmp_path, capsys, monkeypatch, fake, status, reason, code, line
):
    async def with_reason(fetcher, flow, broker, person, household_id, data_dir, now):
        return CaptureResult(status, household_id, broker.id, person.id, reason=reason)

    monkeypatch.setattr(cli, "capture", with_reason)
    stdin(monkeypatch)
    assert main(argv(tmp_path)) == code
    assert line in capsys.readouterr().out


def test_verify_names_the_block_marker(tmp_path, capsys, no_fetch):
    _save(tmp_path, FIXTURES / "capture" / "blocked.html")
    main(argv(tmp_path, "verify"))
    assert 'looks like a block page (marker "' in capsys.readouterr().out


def test_a_blocked_result_exits_3_and_suggests_skipped(tmp_path, capsys, monkeypatch, fake):
    fake["status"] = CaptureStatus.BLOCKED
    stdin(monkeypatch)
    assert main(argv(tmp_path)) == 3
    out = capsys.readouterr().out
    assert "skipped" in out and "blocked" in out


@pytest.mark.parametrize("status", [CaptureStatus.ERROR, CaptureStatus.OFF_DOMAIN])
def test_error_results_exit_1(tmp_path, capsys, monkeypatch, fake, status):
    fake["status"] = status
    stdin(monkeypatch)
    assert main(argv(tmp_path)) == 1
    assert status.value in capsys.readouterr().out


def test_capture_that_cannot_start_chromium_exits_2(tmp_path, capsys, monkeypatch, fake):
    async def none(stack):
        return None

    monkeypatch.setattr(cli, "_start_fetcher", none)
    stdin(monkeypatch)
    assert main(argv(tmp_path)) == 2
    assert fake["capture"] == 0


def _save(tmp_path, html: Path = PAGE, stamp="20260101T000000Z") -> Path:
    folder = capture_dir(tmp_path, HID, BROKER)
    folder.mkdir(parents=True)
    dest = folder / f"{stamp}.html"
    shutil.copy(html, dest)
    return dest


@pytest.fixture
def no_fetch(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("verify must not fetch")

    monkeypatch.setattr(cli, "_start_fetcher", boom)
    monkeypatch.setattr(cli, "capture", boom)


def test_verify_prints_masked_rows_and_exits_0(tmp_path, capsys, no_fetch):
    _save(tmp_path)
    assert main(argv(tmp_path, "verify")) == 0
    out = capsys.readouterr().out
    assert "cards 3" in out and "fields:" in out and "name 2" in out
    assert "J*** S****" in out and ("match" in out or "no match" in out)
    assert "John" not in out and "Smith" not in out and "Raleigh" not in out
    assert "https://" not in out or "/…" in out


def test_verify_with_no_capture_exits_1(tmp_path, capsys, no_fetch):
    assert main(argv(tmp_path, "verify")) == 1
    assert "no capture" in capsys.readouterr().out


def test_verify_with_zero_cards_exits_1(tmp_path, capsys, no_fetch):
    _save(tmp_path, FIXTURES / "capture" / "blocked.html")
    assert main(argv(tmp_path, "verify")) == 1
    out = capsys.readouterr().out
    assert "cards 0" in out


def test_verify_file_option_reads_that_page(tmp_path, capsys, no_fetch):
    assert main(argv(tmp_path, "verify", BROKER, "parent-1", "--file", str(PAGE))) == 0
    assert "cards 3" in capsys.readouterr().out


def test_verify_a_flow_without_selectors_exits_1(tmp_path, capsys, no_fetch):
    flows = tmp_path / "f.yaml"
    flows.write_text(
        "flows:\n  - broker_id: peoplefinder-example\n"
        '    url_template: "https://peoplefinder.example.test/s?q={last}"\n'
    )
    args = argv(tmp_path, "verify", BROKER, "parent-1", "--file", str(PAGE))
    args[args.index("--flows") + 1] = str(flows)
    assert main(args) == 1
    assert "no selectors" in capsys.readouterr().out


def test_flows_default_is_the_draft_in_the_data_dir_else_bundled(tmp_path, capsys, no_fetch):
    args = argv(tmp_path, "verify", BROKER, "parent-1", "--file", str(PAGE))
    i = args.index("--flows")
    del args[i : i + 2]
    assert main(args) == 2  # bundled file has no flow for it
    assert "no flow" in capsys.readouterr().err
    shutil.copy(FLOWS, tmp_path / "flows.draft.yaml")
    assert main(args) == 0  # the draft is used
    # an explicit --flows wins over the draft
    (tmp_path / "flows.draft.yaml").write_text("flows: []\n")
    assert main([*args, "--flows", str(FLOWS)]) == 0


def test_a_bad_flows_file_is_one_line_exit_2(tmp_path, capsys, no_fetch):
    bad = tmp_path / "bad.yaml"
    bad.write_text("flows:\n  - broker_id: peoplefinder-example\n    url_template: http://x\n")
    args = argv(tmp_path, "verify")
    args[args.index("--flows") + 1] = str(bad)
    assert main(args) == 2
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_help_describes_both_commands(capsys):
    with pytest.raises(SystemExit):
        main(["flow", "--help"])
    out = capsys.readouterr().out
    assert "capture" in out and "verify" in out and "interactive" in out


# ---- re-scan wiring


def _run_args(tmp_path):
    return [
        "run",
        "--household",
        str(EXAMPLE),
        "--catalog",
        str(FIXTURES / "catalog.yaml"),
        "--fixtures",
        str(FIXTURES / "search"),
        "--data-dir",
        str(tmp_path),
    ]


def _evidence(tmp_path) -> Path:
    return EvidenceLog(tmp_path, HID).path


def test_run_skips_a_pair_with_a_recent_found_line(tmp_path, capsys):
    assert main(_run_args(tmp_path)) == 0  # first cycle: creates the evidence file
    capsys.readouterr()
    log = _evidence(tmp_path)
    recent = {
        "at": (utcnow() - timedelta(days=1)).isoformat(),
        "household_id": HID,
        "step": "search",
        "person_id": "parent-1",
        "broker_id": "spokeo",
        "status": "found",
    }
    log.write_text(json.dumps(recent) + "\n")
    assert main(_run_args(tmp_path)) == 0
    lines = [json.loads(x) for x in log.read_text().splitlines() if x]
    rescan = [x for x in lines if x["step"] == "rescan"]
    assert len(rescan) == 1 and rescan[0]["not_due"] == 1
    searched = [(x["person_id"], x["broker_id"]) for x in lines if x["step"] == "search"]
    assert searched.count(("parent-1", "spokeo")) == 1  # only the line planted above
    assert len(searched) == 6  # five pairs searched now, plus that one


def test_a_garbled_evidence_line_warns_once_and_the_cycle_completes(tmp_path, capsys):
    assert main(_run_args(tmp_path)) == 0
    capsys.readouterr()
    log = _evidence(tmp_path)
    log.write_text(log.read_text() + "{not json\n")
    code = main(_run_args(tmp_path))
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("dbr: evidence log unreadable; re-scan gap not applied") == 1
    assert "sending off" in out
