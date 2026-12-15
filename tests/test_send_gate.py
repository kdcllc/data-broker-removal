"""The two-key send gate: the Azure switch (DBR_SENDING_ENABLED) and the household's own
switch (sending_requested in its settings file). Nothing goes out unless both are on:
not a request through the outbox, not a confirmation link. Offline: no SMTP server, no
broker site."""

from __future__ import annotations

import io
import sys
import urllib.request
from datetime import UTC, datetime

import pytest

from dbr.cli import main
from dbr.evidence import EvidenceLog
from dbr.gate import SendGate, load_gate, send_gate
from dbr.household_settings import (
    HouseholdSettings,
    dump_settings,
    load_settings,
    settings_path,
    update_settings,
)

from .conftest import EXAMPLE, FIXTURES, household_switch_on

HID = "example-family"
COMBOS = [(False, False), (False, True), (True, False), (True, True)]
MAIL_ENV = (
    "DBR_SMTP_HOST",
    "DBR_SMTP_PORT",
    "DBR_SMTP_USERNAME",
    "DBR_SMTP_PASSWORD",
    "DBR_IMAP_HOST",
    "DBR_IMAP_PORT",
    "DBR_IMAP_USERNAME",
    "DBR_IMAP_PASSWORD",
    "DBR_IMAP_AUTHSERV_ID",
    "DBR_MAIL_VAULT_URI",
)


def _env(monkeypatch, azure: bool) -> None:
    for name in MAIL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DBR_SENDING_ENABLED", "true" if azure else "false")


@pytest.mark.parametrize(
    ("azure", "household", "label"),
    [
        (False, False, "off (Azure switch off; your switch off)"),
        (False, True, "off (Azure switch off)"),
        (True, False, "off (your switch off)"),
        (True, True, "on"),
    ],
)
def test_the_gate_is_on_only_with_both_keys(azure, household, label):
    gate = SendGate(azure, household)
    assert gate.on is (azure and household)
    assert gate.label == label


def test_a_household_without_readable_settings_holds_sending():
    gate = send_gate(True, None, "settings file not valid")
    assert not gate.on and gate.label == "off (your switch off: settings file not valid)"


def test_load_gate_reads_the_settings_file_and_never_raises(tmp_path):
    assert load_gate(True, tmp_path, HID)[0] == SendGate(True, False)  # no file: off
    household_switch_on(tmp_path)
    gate, stored = load_gate(True, tmp_path, HID)
    assert gate.on and stored is not None and stored.sending_requested_by == "owner"
    assert not load_gate(False, tmp_path, HID)[0].on
    # A file that is not valid at all: off, with a reason, and no exception.
    settings_path(tmp_path, HID).write_text("schedule: hourly\nsending_requested: true\n")
    gate, stored = load_gate(True, tmp_path, HID)
    assert stored is None and not gate.on and "not valid" in gate.label


def test_a_broken_owner_choice_holds_sending_even_with_the_switch_on(tmp_path):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("sending_requested: true\ndisabled_brokers: [Not A Slug]\n")
    gate, stored = load_gate(True, tmp_path, HID)
    assert stored is not None and stored.notes == [
        "disabled_brokers: not valid, read as the default"
    ]
    assert stored.sending_requested and not gate.on
    assert gate.label == "off (your switch off: a choice in the settings file is not valid)"


@pytest.mark.parametrize("value", ['"true"', '"yes"', "1", '"on"'])
def test_only_a_real_true_turns_the_household_switch_on(tmp_path, value):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text(f"sending_requested: {value}\n")
    gate, stored = load_gate(True, tmp_path, HID)
    assert stored is not None and not stored.sending_requested and not gate.on


# --- every path uses both keys ------------------------------------------------------------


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


@pytest.mark.parametrize(("azure", "household"), COMBOS)
def test_the_outbox_holds_every_request_unless_both_keys_are_on(
    tmp_path, capsys, monkeypatch, azure, household
):
    _env(monkeypatch, azure)
    if household:
        household_switch_on(tmp_path)
    assert main(_run_args(tmp_path)) == 0
    out = capsys.readouterr().out
    lines = [x for x in EvidenceLog(tmp_path, HID).read() if x["step"] == "outbox"]
    assert lines and all(x["status"] == "held" for x in lines)
    reasons = {x["status_reason"] for x in lines if x["channel"] == "email"}
    if azure and household:
        # The gate let it through; with no SMTP transport configured nothing could go.
        assert reasons == {"no email transport"}
        assert "Sending: on" in out
    else:
        assert reasons == {"sending is off"}
        assert "Sending: off (" in out


def _inbox_args(tmp_path):
    return [
        "inbox",
        "--household",
        str(EXAMPLE),
        "--catalog",
        str(FIXTURES / "search_catalog.yaml"),
        "--data-dir",
        str(tmp_path),
        "--mailbox-dir",
        str(FIXTURES / "mail"),
    ]


@pytest.mark.parametrize(("azure", "household"), COMBOS)
def test_a_confirmation_link_is_opened_only_with_both_keys(
    tmp_path, capsys, monkeypatch, azure, household
):
    _env(monkeypatch, azure)
    monkeypatch.setenv("DBR_IMAP_AUTHSERV_ID", "mail.example.test")
    monkeypatch.setitem(sys.modules, "playwright", None)
    requested = []

    class Resp(io.BytesIO):
        def getcode(self):
            return 200

    def fake_open(self, req, data=None, timeout=None):
        requested.append(req.full_url)
        return Resp(b"ok")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    EvidenceLog(tmp_path, HID).write(
        "outbox", broker_id="peoplefinder-example", listing_key="3f2a9c1b7d000000", status="sent"
    )
    if household:
        household_switch_on(tmp_path)
    assert main(_inbox_args(tmp_path)) == 0
    out = capsys.readouterr().out
    if azure and household:
        assert len(requested) == 1 and "links held 0 · opened 1" in out
    else:
        assert requested == [] and "links held 1 · opened 0" in out


def test_check_shows_both_keys(tmp_path, capsys, monkeypatch):
    _env(monkeypatch, True)
    args = ["check", "--household", str(EXAMPLE), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    assert "Sending: off (your switch off)" in capsys.readouterr().out
    household_switch_on(tmp_path)
    update_settings(
        tmp_path, HID, lambda s: s.model_copy(update={"disabled_brokers": ["spokeo", "gone"]})
    )
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "Sending: on" in out and "11 brokers, 1 turned off for this household" in out


def test_a_cycle_with_a_broken_settings_file_still_runs_and_holds(tmp_path, capsys, monkeypatch):
    _env(monkeypatch, True)
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("sending_requested: true\nletter_intro: see https://x.example.test\n")
    assert main(_run_args(tmp_path)) == 0
    captured = capsys.readouterr()
    assert "Sending: off (your switch off: a choice in the settings file is not valid)" in (
        captured.out
    )
    assert "dbr: settings: letter_intro: breaks a wording rule, read as none" in captured.err
    assert "https" not in captured.err  # the value is never echoed
    lines = [x for x in EvidenceLog(tmp_path, HID).read() if x["step"] == "outbox"]
    assert lines and all(x["status_reason"] == "sending is off" for x in lines)


def test_a_write_over_a_broken_choice_turns_the_household_switch_off(tmp_path):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text(
        dump_settings(HouseholdSettings(household_id=HID, sending_requested=True))
        + "disabled_brokers: 7\n"
    )
    # A job recording a start time: the broken value is dropped, and sending goes off with
    # it, so the default (no broker off) is never taken as the owner's yes.
    at = datetime(2026, 12, 15, 12, tzinfo=UTC)
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"last_cycle_started_at": at}))
    stored = load_settings(tmp_path, HID)
    assert stored.notes == [] and not stored.sending_requested and stored.disabled_brokers == []
