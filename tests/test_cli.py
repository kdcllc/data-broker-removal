from dbr.cli import main

from .conftest import EXAMPLE, FIXTURES, NAMES


def test_cli_runs_a_cycle_and_prints_no_names(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DBR_SENDING_ENABLED", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    code = main(
        [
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
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "sending off" in out and "held" in out
    assert not any(n in out for n in NAMES)


def test_cli_without_household_explains(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DBR_HOUSEHOLD_FILE", raising=False)
    code = main(["run", "--fixtures", str(tmp_path)])
    assert code == 2 and "household" in capsys.readouterr().err


def test_cli_clears_checkpoints_after_a_cycle(tmp_path, monkeypatch):
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    args = ["run", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    args += ["--fixtures", str(FIXTURES / "search"), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    assert not list((tmp_path / "checkpoints").rglob("*.json"))


def test_cli_validation_errors_never_echo_values(tmp_path, capsys, monkeypatch):
    bad = tmp_path / "household.yaml"
    bad.write_text(
        "id: x\nresidence_state: NC\ncontact_email: a@b.test\n"
        "members:\n  - id: p\n    full_name: Secret Person\n    consent: maybe\n"
    )
    code = main(["run", "--household", str(bad), "--fixtures", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 2 and "consent" in err and "Secret Person" not in err and "maybe" not in err


def test_check_reports_counts_only(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DBR_SENDING_ENABLED", raising=False)
    code = main(["check", "--household", str(EXAMPLE), "--data-dir", str(tmp_path / "d")])
    out = capsys.readouterr().out
    assert code == 0
    assert "3 members, 2 may act" in out and "data directory: writable" in out
    assert "sending: off" in out
    assert not any(n in out for n in NAMES)
    assert not list((tmp_path / "d").iterdir())  # leaves nothing behind


def test_check_fails_on_a_missing_household(tmp_path, capsys):
    code = main(["check", "--household", str(tmp_path / "nope.yaml")])
    assert code == 2 and "dbr:" in capsys.readouterr().err


def _saved_args(tmp_path):
    return [
        "run",
        "--household",
        str(EXAMPLE),
        "--catalog",
        str(FIXTURES / "search_catalog.yaml"),
        "--searcher",
        "saved",
        "--pages",
        str(FIXTURES / "pages"),
        "--flows",
        str(FIXTURES / "search_flows.yaml"),
        "--data-dir",
        str(tmp_path),
    ]


def test_cli_saved_searcher_prints_outcome_counts_and_no_names(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DBR_SENDING_ENABLED", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    code = main(_saved_args(tmp_path))
    out = capsys.readouterr().out
    assert code == 0
    assert "searches found 2 · none 2 · blocked 2 · no_flow 2 · error 0" in out
    assert not any(n in out for n in NAMES)
    assert "http" not in out and "example.test" not in out
    assert not list((tmp_path / "checkpoints").rglob("*.json"))


def test_cli_saved_searcher_needs_pages(tmp_path, capsys):
    args = _saved_args(tmp_path)
    i = args.index("--pages")
    del args[i : i + 2]
    assert main(args) == 2 and "--pages" in capsys.readouterr().err


def test_cli_rejects_a_flow_off_the_broker_domain(tmp_path, capsys):
    flows = tmp_path / "flows.yaml"
    flows.write_text(
        "flows:\n  - broker_id: peoplefinder-example\n"
        '    url_template: "https://elsewhere.example.test/s?q={full}"\n'
    )
    args = _saved_args(tmp_path)
    args[args.index("--flows") + 1] = str(flows)
    assert main(args) == 2 and "search flows" in capsys.readouterr().err


def test_cli_fixtures_searcher_needs_fixtures(tmp_path, capsys):
    code = main(["run", "--household", str(EXAMPLE), "--data-dir", str(tmp_path)])
    assert code == 2 and "--fixtures" in capsys.readouterr().err


def test_cli_browser_without_playwright_explains(tmp_path, capsys, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    args = _saved_args(tmp_path)
    args[args.index("saved")] = "browser"
    code = main(args)
    err = capsys.readouterr().err
    assert code == 2
    assert "uv sync --extra browser" in err and "playwright install chromium" in err
    assert len(err.strip().splitlines()) == 1


def test_cli_browser_that_cannot_start_chromium_explains(tmp_path, capsys, monkeypatch):
    import dbr.search.fetch as fetch

    class NoChromium:
        async def start(self):
            raise RuntimeError("Executable doesn't exist")

    monkeypatch.setattr(fetch, "import_playwright", lambda: NoChromium)
    args = _saved_args(tmp_path)
    args[args.index("saved")] = "browser"
    code = main(args)
    err = capsys.readouterr().err
    assert code == 2 and "playwright install chromium" in err
