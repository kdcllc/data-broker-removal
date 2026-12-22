import pytest

from dbr.cli import main

from .conftest import EXAMPLE, FIXTURES, NAMES, household_switch_on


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
    assert "Sending: off (Azure switch off; your switch off)" in out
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


MAIL_ENV_NAMES = [
    "DBR_SMTP_HOST",
    "DBR_SMTP_PORT",
    "DBR_SMTP_USERNAME",
    "DBR_SMTP_PASSWORD",
    "DBR_IMAP_HOST",
    "DBR_IMAP_PORT",
    "DBR_IMAP_USERNAME",
    "DBR_IMAP_PASSWORD",
    "DBR_IMAP_AUTHSERV_ID",
    "DBR_SENDING_ENABLED",
    "AZURE_OPENAI_ENDPOINT",
    "DBR_MAIL_VAULT_URI",
    "AZURE_CLIENT_ID",
]


def _no_mail_env(monkeypatch):
    for name in MAIL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _sent_request(tmp_path):
    """The outbox line for the request that fixture 01 answers ([ref 3f2a9c1b7d])."""
    from dbr.evidence import EvidenceLog

    EvidenceLog(tmp_path, "example-family").write(
        "outbox",
        person_id="parent-1",
        broker_id="peoplefinder-example",
        listing_key="3f2a9c1b7d000000",
        channel="email",
        letter="listing",
        legal_basis="voluntary",
        law_state=None,
        status="sent",
        outcome="sent",
    )


def _inbox_args(tmp_path):
    return [
        "inbox",
        "--household",
        str(EXAMPLE),
        "--catalog",
        str(FIXTURES / "search_catalog.yaml"),
        "--data-dir",
        str(tmp_path),
    ]


def test_cli_inbox_reads_a_mailbox_dir_and_prints_counts_only(tmp_path, capsys, monkeypatch):
    import sys

    _no_mail_env(monkeypatch)
    monkeypatch.setenv("DBR_IMAP_AUTHSERV_ID", "mail.example.test")
    monkeypatch.setitem(sys.modules, "playwright", None)  # the inbox never needs a browser
    _sent_request(tmp_path)
    code = main([*_inbox_args(tmp_path), "--mailbox-dir", str(FIXTURES / "mail")])
    out = capsys.readouterr().out
    assert code == 0
    assert "inbox 9 read (0 rechecked)" in out
    assert (
        "replies confirmed 1 · needs_confirmation 1 · needs_info 1 · rejected 1 · "
        "auto_reply 1 · unknown 1 · unrelated 2 · suspicious 1"
    ) in out
    assert "unverified (not counted as confirmed): confirmed 0" in out
    assert "links held 1 · opened 0 · failed 0 · no_link 0 · skipped 0 · expired 0" in out
    assert "sender checks: on" in out
    assert "Sending: off (Azure switch off; your switch off)" in out
    assert "@" not in out and "http" not in out and "example.test" not in out
    assert not any(n in out for n in NAMES)
    assert (tmp_path / "inbox" / "example-family.json").is_file()

    # a second run reads no new mail, only the held link and the unknown mail again
    assert main([*_inbox_args(tmp_path), "--mailbox-dir", str(FIXTURES / "mail")]) == 0
    assert "inbox 2 read (2 rechecked)" in capsys.readouterr().out


def test_cli_inbox_without_authserv_id_counts_unverified_separately(tmp_path, capsys, monkeypatch):
    _no_mail_env(monkeypatch)
    code = main([*_inbox_args(tmp_path), "--mailbox-dir", str(FIXTURES / "mail")])
    out = capsys.readouterr().out
    assert code == 0
    assert "replies confirmed 0 · " in out
    assert "unverified (not counted as confirmed): confirmed 1" in out
    # both confirmation requests (the real one and the spoofed one): sender not proven
    assert "held 0 · opened 0 · failed 0 · no_link 0 · skipped 2" in out
    assert "sender checks: off (set DBR_IMAP_AUTHSERV_ID)" in out


def test_cli_inbox_without_imap_config_explains(tmp_path, capsys, monkeypatch):
    _no_mail_env(monkeypatch)
    code = main(_inbox_args(tmp_path))
    err = capsys.readouterr().err
    assert code == 2 and "IMAP is not configured" in err
    assert len(err.strip().splitlines()) == 1


def test_cli_inbox_with_a_missing_mailbox_dir_is_one_line(tmp_path, capsys, monkeypatch):
    _no_mail_env(monkeypatch)
    code = main([*_inbox_args(tmp_path), "--mailbox-dir", str(tmp_path / "nope")])
    err = capsys.readouterr().err
    assert code == 2 and "--mailbox-dir" in err
    assert len(err.strip().splitlines()) == 1


def test_cli_inbox_with_sending_on_opens_the_link_without_a_browser(tmp_path, capsys, monkeypatch):
    import io
    import sys
    import urllib.request

    _no_mail_env(monkeypatch)
    monkeypatch.setenv("DBR_SENDING_ENABLED", "true")
    monkeypatch.setenv("DBR_IMAP_AUTHSERV_ID", "mail.example.test")
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    requested = []

    class Resp(io.BytesIO):
        def getcode(self):
            return 200

    def fake_open(self, req, data=None, timeout=None):
        requested.append((req.get_method(), req.full_url))
        return Resp(b"ok")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    _sent_request(tmp_path)
    household_switch_on(
        tmp_path, catalog=FIXTURES / "search_catalog.yaml"
    )  # both keys: the Azure switch above and the household's
    code = main([*_inbox_args(tmp_path), "--mailbox-dir", str(FIXTURES / "mail")])
    out = capsys.readouterr().out
    assert code == 0
    assert "links held 0 · opened 1 · failed 0" in out and "Sending: on" in out
    assert requested == [
        ("GET", "https://peoplefinder.example.test/optout/confirm?token=fict-0001")
    ]
    assert "http" not in out


def test_cli_inbox_reports_where_a_failed_fetch_stopped(tmp_path, capsys, monkeypatch):
    import imaplib

    _no_mail_env(monkeypatch)
    monkeypatch.setenv("DBR_IMAP_HOST", "mail.example.test")
    monkeypatch.setenv("DBR_IMAP_USERNAME", "removals@example.test")
    monkeypatch.setenv("DBR_IMAP_PASSWORD", "cli-secret-test")

    class Box:
        def __init__(self, *a, **kw):
            pass

        def login(self, *a):
            return "OK", []

        def select(self, *a, **kw):
            return "OK", [b"2"]

        def response(self, code):
            return code, [b"5"]

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1 2"]
            if args[0] == "1":
                raw = (FIXTURES / "mail" / "04-rejected.eml").read_bytes()
                return "OK", [(b"1 (BODY[] {1}", raw), b")"]
            return "NO", [b"try later"]

        def logout(self):
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Box)
    code = main(_inbox_args(tmp_path))
    out = capsys.readouterr().out
    assert code == 0 and "inbox 1 read" in out
    assert "stopped at a mail the server did not return; it is read again next run" in out


@pytest.mark.parametrize("command", ["check", "run", "inbox"])
@pytest.mark.parametrize("variable", ["DBR_SMTP_PORT", "DBR_IMAP_PORT", "DBR_IMAP_AUTHSERV_ID"])
def test_cli_bad_settings_are_one_line_naming_the_variable(
    tmp_path, capsys, monkeypatch, command, variable
):
    _no_mail_env(monkeypatch)
    monkeypatch.setenv(variable, "not valid; 99999")
    code = main([command, "--household", str(EXAMPLE), "--data-dir", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 2 and variable in err
    assert "99999" not in err and len(err.strip().splitlines()) == 1


def test_cli_inbox_mail_errors_are_one_line(tmp_path, capsys, monkeypatch):
    import imaplib

    _no_mail_env(monkeypatch)
    monkeypatch.setenv("DBR_IMAP_HOST", "mail.example.test")
    monkeypatch.setenv("DBR_IMAP_USERNAME", "removals@example.test")
    monkeypatch.setenv("DBR_IMAP_PASSWORD", "cli-secret-test")

    def refuse(*a, **kw):
        raise ConnectionRefusedError("refused cli-secret-test")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", refuse)
    code = main(_inbox_args(tmp_path))
    err = capsys.readouterr().err
    assert code == 1 and "ConnectionRefusedError" in err and "cli-secret-test" not in err


def test_cli_run_gives_the_outbox_smtp_but_sends_nothing_with_sending_off(
    tmp_path, capsys, monkeypatch
):
    import smtplib

    _no_mail_env(monkeypatch)
    monkeypatch.setenv("DBR_SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("DBR_SMTP_USERNAME", "removals@example.test")
    monkeypatch.setenv("DBR_SMTP_PASSWORD", "cli-secret-test")
    built = []

    import dbr.cli as cli

    real = cli.smtp_from_settings

    def spy(settings, household):
        t = real(settings, household)
        built.append(t)
        return t

    def no_connection(*a, **kw):
        raise AssertionError("sending is off: no SMTP connection")

    monkeypatch.setattr(cli, "smtp_from_settings", spy)
    monkeypatch.setattr(smtplib, "SMTP", no_connection)
    monkeypatch.setattr(smtplib, "SMTP_SSL", no_connection)
    args = ["run", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    args += ["--fixtures", str(FIXTURES / "search"), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    assert built and built[0] is not None
    assert "sending off" in capsys.readouterr().out


def test_the_catalog_setting_is_the_default_catalog(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DBR_CATALOG_FILE", str(FIXTURES / "catalog.yaml"))
    args = ["check", "--household", str(EXAMPLE), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    assert "catalog: 3 brokers" in capsys.readouterr().out


# --- dbr letters, the ledger and dbr check ----------------------------------------------

LETTERS = ["letters", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]


def _queue_one_letter(tmp_path):
    from datetime import UTC, datetime

    from dbr.ledger import Ledger
    from dbr.models import LetterKind, Listing

    url = "https://spokeo.example.test/p/9"
    key = Listing(
        household_id="example-family", person_id="parent-1", broker_id="spokeo", url=url, name="x"
    ).key
    Ledger(tmp_path, "example-family").queue(
        LetterKind.LISTING, "parent-1", "spokeo", key, url, datetime.now(UTC)
    )
    return key


def _clean_env(monkeypatch, azure="false"):
    for name in ("DBR_SMTP_HOST", "DBR_MAIL_VAULT_URI", "AZURE_OPENAI_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DBR_SENDING_ENABLED", azure)


def test_letters_with_the_gate_off_prints_the_sending_line_and_does_nothing(
    tmp_path, capsys, monkeypatch
):
    _clean_env(monkeypatch)
    _queue_one_letter(tmp_path)
    assert main([*LETTERS, "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "letters: nothing done" in out and "Sending: off" in out
    assert not (tmp_path / "evidence").exists()


def test_letters_with_both_keys_on_sends_the_queued_letter_once(tmp_path, capsys, monkeypatch):
    from dbr import cli
    from dbr.outbox import RecordingTransport

    _clean_env(monkeypatch, "true")
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
    key = _queue_one_letter(tmp_path)
    transport = RecordingTransport()
    monkeypatch.setattr(cli, "smtp_from_settings", lambda s, h: transport)
    assert main([*LETTERS, "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "sent 1" in out and "Sending: on" in out and not any(n in out for n in NAMES)
    assert main([*LETTERS, "--data-dir", str(tmp_path)]) == 0
    assert len(transport.sent) == 1 and key[:10] in transport.sent[0]["subject"]


@pytest.mark.parametrize("command", ["run", "letters", "inbox"])
def test_an_unreadable_ledger_exits_2_and_sends_nothing(tmp_path, capsys, monkeypatch, command):
    from dbr import cli
    from dbr.outbox import RecordingTransport

    _clean_env(monkeypatch, "true")
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "example-family.json").write_text("{not json")
    transport = RecordingTransport()
    monkeypatch.setattr(cli, "smtp_from_settings", lambda s, h: transport)
    args = {
        "run": ["run", "--household", str(EXAMPLE), "--fixtures", str(FIXTURES / "search")],
        "letters": LETTERS[:3],
        "inbox": ["inbox", "--household", str(EXAMPLE), "--mailbox-dir", str(FIXTURES / "mail")],
    }[command]
    catalog = ["--catalog", str(FIXTURES / "catalog.yaml")]
    code = main([*args, *catalog, "--data-dir", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == 2 and "request ledger" in captured.err and transport.sent == []


def test_check_lists_brokers_on_and_off_the_mode_and_open_requests(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    _queue_one_letter(tmp_path)
    args = ["check", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    assert main([*args, "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "3 brokers, 3 on, 0 off" in out
    assert "letter mode: matched" in out and "open requests: queued 1" in out


def test_the_brokers_evidence_line_names_owner_choices_and_counts_default_off(
    tmp_path, monkeypatch
):
    from dbr.evidence import EvidenceLog

    _clean_env(monkeypatch)
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "brokers:\n"
        "  - {id: spokeo, name: Spokeo, domain: spokeo.com, kind: people_search}\n"
        "  - {id: sleepy, name: Sleepy, domain: sleepy.test, kind: people_search,"
        " default_off: true}\n"
        "  - {id: other, name: Other, domain: other.test, kind: people_search}\n"
    )
    from dbr.household_settings import update_settings

    update_settings(
        tmp_path / "d",
        "example-family",
        lambda s: s.model_copy(update={"disabled_brokers": ["other"]}),
    )
    code = main(
        [
            "run",
            "--household",
            str(EXAMPLE),
            "--catalog",
            str(catalog),
            "--fixtures",
            str(FIXTURES / "search"),
            "--data-dir",
            str(tmp_path / "d"),
        ]
    )
    assert code == 0
    line = next(
        x for x in EvidenceLog(tmp_path / "d", "example-family").read() if x["step"] == "brokers"
    )
    assert line["broker_ids"] == ["other"] and line["default_off"] == 1


def _thread_in(state, *, kind=None, epoch=0):
    from datetime import UTC, datetime

    from dbr.ledger import Message, MessageStatus, Thread

    at = datetime(2026, 12, 1, tzinfo=UTC)
    messages = []
    if kind is not None:
        messages = [
            Message(id="m1", kind=kind, epoch=epoch, reserved_at=at, status=MessageStatus.SENT)
        ]
    from dbr.models import LetterKind

    return Thread(
        key="k" * 16,
        person_id="parent-1",
        broker_id="spokeo",
        kind=LetterKind.LISTING,
        state=state,
        epoch=epoch,
        messages=messages,
    )


def test_the_check_words_match_the_brokers_page():
    from dbr import cli
    from dbr.ledger import ThreadState
    from dbr.models import LetterKind
    from dbr.web.app import STATUS_LABELS
    from dbr.web.status import thread_label

    cases = [(s, None) for s in ThreadState]
    cases += [(ThreadState.SENT, LetterKind.REMINDER), (ThreadState.SENT, LetterKind.FINAL_NOTICE)]
    for state, kind in cases:
        t = _thread_in(state, kind=kind)
        assert cli._thread_word(t) == STATUS_LABELS[thread_label(t)], (state, kind)


def test_check_counts_waiting_reminder_and_final_notice_apart(tmp_path, capsys, monkeypatch):
    from dbr import cli
    from dbr.ledger import Ledger, ThreadState
    from dbr.models import LetterKind

    _clean_env(monkeypatch)
    threads = [
        _thread_in(ThreadState.SENT),
        _thread_in(ThreadState.SENT),
        _thread_in(ThreadState.SENT, kind=LetterKind.REMINDER),
        _thread_in(ThreadState.SENT, kind=LetterKind.FINAL_NOTICE),
        _thread_in(ThreadState.NO_ANSWER),
    ]
    monkeypatch.setattr(Ledger, "threads", lambda self: threads)
    args = ["check", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    assert cli.main([*args, "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert (
        "open requests: final notice sent 1 · no answer 1 · reminder sent 1 · waiting for reply 2"
        in out
    )


def _break_ledger(tmp_path):
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / "example-family.json").write_text("{not json")


def test_a_ledger_error_inside_the_cycle_does_not_say_nothing_was_sent(
    tmp_path, capsys, monkeypatch
):
    from dbr import cli
    from dbr.ledger import LedgerError

    _clean_env(monkeypatch)

    async def boom(workflow, request):
        raise LedgerError("gone")

    monkeypatch.setattr(cli, "run_cycle", boom)
    run = ["run", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    code = main([*run, "--fixtures", str(FIXTURES / "search"), "--data-dir", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 2 and "nothing was sent" not in err and "may have been sent" in err


def test_a_ledger_error_before_the_cycle_still_says_nothing_was_sent(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    _break_ledger(tmp_path)
    run = ["run", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    code = main([*run, "--fixtures", str(FIXTURES / "search"), "--data-dir", str(tmp_path)])
    assert code == 2 and "nothing was sent" in capsys.readouterr().err


def test_a_ledger_error_in_the_letters_pass_does_not_say_nothing_was_sent(
    tmp_path, capsys, monkeypatch
):
    from dbr import cli
    from dbr.ledger import LedgerError
    from dbr.outbox import RecordingTransport

    _clean_env(monkeypatch, "true")
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")

    async def boom(**kwargs):
        raise LedgerError("gone")

    monkeypatch.setattr(cli, "letters_pass", boom)
    monkeypatch.setattr(cli, "smtp_from_settings", lambda s, h: RecordingTransport())
    code = main([*LETTERS, "--data-dir", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 2 and "nothing was sent" not in err and "may have been sent" in err


def test_cli_clears_checkpoints_when_a_cycle_fails(tmp_path, monkeypatch):
    """A failed cycle leaves no personal data behind in checkpoint files, and checkpoints a
    killed run left are cleared before the next cycle starts."""
    import dbr.cli

    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("DBR_SENDING_ENABLED", raising=False)
    checkpoints = tmp_path / "checkpoints" / "example-family"
    checkpoints.mkdir(parents=True)
    (checkpoints / "left-by-a-killed-run.json").write_text("{}")
    seen: list[list[str]] = []

    async def failing_cycle(workflow, request):
        seen.append(sorted(p.name for p in checkpoints.glob("*.json")))
        (checkpoints / "mid-cycle.json").write_text("{}")
        raise RuntimeError("cycle failed")

    monkeypatch.setattr(dbr.cli, "run_cycle", failing_cycle)
    args = ["run", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    args += ["--fixtures", str(FIXTURES / "search"), "--data-dir", str(tmp_path)]
    with pytest.raises(RuntimeError):
        main(args)
    assert seen == [[]]  # the stale checkpoint was gone before the cycle began
    assert not list((tmp_path / "checkpoints").rglob("*.json"))


def test_a_failed_checkpoint_clear_does_not_hide_the_cycle_error(tmp_path, monkeypatch, capsys):
    """The cycle's own error comes out, not the clear's; the clear's error is named by its
    class only."""
    import dbr.cli

    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("DBR_SENDING_ENABLED", raising=False)
    calls = []

    def clear(path):
        calls.append(path)
        if len(calls) > 1:  # the first clear (stale files) works; the one in finally fails
            raise PermissionError("secret-path-detail")
        return 0

    async def failing_cycle(workflow, request):
        raise RuntimeError("cycle failed")

    monkeypatch.setattr(dbr.cli, "clear_checkpoints", clear)
    monkeypatch.setattr(dbr.cli, "run_cycle", failing_cycle)
    args = ["run", "--household", str(EXAMPLE), "--catalog", str(FIXTURES / "catalog.yaml")]
    args += ["--fixtures", str(FIXTURES / "search"), "--data-dir", str(tmp_path)]
    with pytest.raises(RuntimeError, match="cycle failed"):
        main(args)
    err = capsys.readouterr().err
    assert len(calls) == 2 and "PermissionError" in err and "secret-path-detail" not in err
