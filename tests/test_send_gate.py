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

from dbr.catalog import load_catalog
from dbr.cli import main
from dbr.evidence import EvidenceLog
from dbr.gate import LETTERS_CHANGED, LiveGate, SendGate, fingerprint_for, load_gate, send_gate
from dbr.household_settings import (
    HouseholdSettings,
    dump_settings,
    load_settings,
    settings_path,
    update_settings,
)
from dbr.models import Address
from dbr.profiles import load_household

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


def _gate(data_dir, azure=True, household=None, brokers=None):
    return load_gate(
        azure,
        data_dir,
        household or load_household(EXAMPLE),
        brokers if brokers is not None else load_catalog(None),
    )


def test_load_gate_reads_the_settings_file_and_never_raises(tmp_path):
    assert _gate(tmp_path)[0] == SendGate(True, False)  # no file: off
    household_switch_on(tmp_path)
    gate, stored = _gate(tmp_path)
    assert gate.on and stored is not None and stored.sending_requested_by == "owner"
    assert not _gate(tmp_path, azure=False)[0].on
    # A file that is not valid at all: off, with a reason, and no exception.
    settings_path(tmp_path, HID).write_text("schedule: hourly\nsending_requested: true\n")
    gate, stored = _gate(tmp_path)
    assert stored is None and not gate.on and "not valid" in gate.label


def test_a_broken_owner_choice_holds_sending_even_with_the_switch_on(tmp_path):
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("sending_requested: true\ndisabled_brokers: [Not A Slug]\n")
    gate, stored = _gate(tmp_path)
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
    gate, stored = _gate(tmp_path)
    assert stored is not None and not stored.sending_requested and not gate.on


# --- the letters the owner read: a change holds sending until they turn it on again ---

CHANGED = f"off ({LETTERS_CHANGED})"


def test_a_switch_turned_on_without_a_fingerprint_holds_sending(tmp_path):
    # An older file, or a hand edit: the switch is on, but for no letters in particular.
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True)
    path.write_text("sending_requested: true\nsending_requested_by: owner\n")
    gate, _ = _gate(tmp_path)
    assert not gate.on and gate.letters_changed and gate.label == CHANGED


def test_a_family_edit_holds_sending(tmp_path):
    household_switch_on(tmp_path)
    assert _gate(tmp_path)[0].on
    h = load_household(EXAMPLE)
    renamed = h.member("parent-2").model_copy(update={"full_name": "Jordan Q Example"})
    edited = h.model_copy(
        update={"members": [m if m.id != "parent-2" else renamed for m in h.members]}
    )
    gate, _ = _gate(tmp_path, household=edited)
    assert not gate.on and gate.label == CHANGED
    # Consent given to someone else is a new letter too.
    agreed = h.model_copy(
        update={
            "members": [
                m.model_copy(update={"consent": "agreed"}) if m.id == "child-1" else m
                for m in h.members
            ]
        }
    )
    assert _gate(tmp_path, household=agreed)[0].label == CHANGED


def test_a_change_of_residence_state_holds_sending(tmp_path):
    household_switch_on(tmp_path)
    h = load_household(EXAMPLE)
    moved = h.model_copy(
        update={
            "residence_state": "CA",
            "members": [
                m.model_copy(update={"addresses": [Address(city="Fresno", state="CA")]})
                for m in h.members
            ],
        }
    )
    gate, _ = _gate(tmp_path, household=moved)
    assert not gate.on and gate.label == CHANGED


def test_a_catalog_change_holds_sending(tmp_path):
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
    brokers = load_catalog(FIXTURES / "catalog.yaml")
    assert _gate(tmp_path, brokers=brokers)[0].on
    # A new removal address for a broker: every letter to it goes elsewhere.
    moved = [
        b.model_copy(update={"privacy_email": "privacy@new.example.test"})
        if b.id == "spokeo"
        else b
        for b in brokers
    ]
    assert _gate(tmp_path, brokers=moved)[0].label == CHANGED
    # A broker gaining a removal email: letters that were not in the previews.
    gained = [
        b.model_copy(update={"privacy_email": "privacy@radaris.example.test"})
        if b.id == "radaris"
        else b
        for b in brokers
    ]
    assert _gate(tmp_path, brokers=gained)[0].label == CHANGED
    # Another catalog altogether.
    assert _gate(tmp_path)[0].label == CHANGED


def test_turning_it_on_again_for_the_new_letters_lets_them_through(tmp_path):
    household_switch_on(tmp_path)
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"letter_closing": "Thanks."}))
    assert _gate(tmp_path)[0].label == CHANGED
    household_switch_on(tmp_path)
    assert _gate(tmp_path)[0].on


def test_the_evidence_log_does_not_change_the_fingerprint(tmp_path):
    household_switch_on(tmp_path)
    EvidenceLog(tmp_path, HID).write(
        "match", cycle_id="c1", person_id="parent-1", broker_id="spokeo", decision="file"
    )
    assert _gate(tmp_path)[0].on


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
        household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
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
    if household:
        household_switch_on(tmp_path, catalog=FIXTURES / "search_catalog.yaml")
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
    # Turning a broker off changed the letters: held until the owner reads them again.
    assert f"Sending: {CHANGED}" in out
    catalog = load_catalog()
    off = load_settings(tmp_path, HID).brokers_off(catalog)
    assert "spokeo" in off and len(off) > 1  # the owner's choice, and the default-off ones
    n_off = len(off & {b.id for b in catalog})
    assert f"{len(catalog)} brokers, {len(catalog) - n_off} on, {n_off} off" in out
    assert "letter mode: matched" in out and "open requests: none" in out
    household_switch_on(tmp_path)
    assert main(args) == 0
    assert "Sending: on" in capsys.readouterr().out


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


# --- a running cycle reads the gate again before each send and each link ------------------


def _live(tmp_path, catalog=None, **kw):
    household = load_household(EXAMPLE)
    brokers = load_catalog(catalog)
    stored = load_settings(tmp_path, HID)
    return LiveGate(
        azure=True,
        data_dir=tmp_path,
        household_id=HID,
        fingerprint=fingerprint_for(household, brokers, stored),
        environ=kw.pop("environ", lambda: "true"),
        **kw,
    )


def _off(tmp_path):
    update_settings(
        tmp_path,
        HID,
        lambda s: s.model_copy(update={"sending_requested": False, "sending_fingerprint": None}),
    )


def test_the_live_gate_reads_the_settings_file_again_after_max_age(tmp_path):
    household_switch_on(tmp_path)
    clock = [0.0]
    gate = _live(tmp_path, max_age=2.0, clock=lambda: clock[0])
    assert gate.on()
    _off(tmp_path)
    clock[0] = 1.0
    assert gate.on()  # a reading at most max_age old
    clock[0] = 2.5
    assert not gate.on() and gate.current().label == "off (your switch off)"


def test_the_live_gate_reads_the_azure_switch_again_and_never_raises_it(tmp_path):
    household_switch_on(tmp_path)
    env = ["true"]
    gate = _live(tmp_path, max_age=0, environ=lambda: env[0])
    assert gate.on()
    env[0] = "false"
    assert not gate.on() and gate.current().label == "off (Azure switch off)"
    low = LiveGate(azure=False, data_dir=tmp_path, household_id=HID, fingerprint="0" * 16)
    assert not low.on()  # the environment cannot raise what the run started with


def test_the_live_gate_holds_letters_other_than_the_run_composes(tmp_path):
    household_switch_on(tmp_path)
    gate = _live(tmp_path, max_age=0)
    assert gate.on()
    # The owner turned it on again for other letters while this run's were composed.
    update_settings(tmp_path, HID, lambda s: s.model_copy(update={"letter_intro": "Hi."}))
    household_switch_on(tmp_path)
    assert not gate.on() and gate.current().letters_changed


def test_turning_the_switch_off_mid_cycle_holds_the_next_send(tmp_path):
    import asyncio

    from dbr.ledger import Ledger
    from dbr.models import ActionStatus, Channel, LegalBasis, RemovalAction
    from dbr.outbox import Outbox, RecordingTransport

    household_switch_on(tmp_path)
    transport = RecordingTransport()
    outbox = Outbox(
        gate=_live(tmp_path, max_age=0),
        evidence=EvidenceLog(tmp_path, HID),
        email=transport,
        ledger=Ledger(tmp_path, HID),
    )

    def action(n: int) -> RemovalAction:
        return RemovalAction(
            household_id=HID,
            person_id="parent-1",
            broker_id="spokeo",
            listing_key=f"{n:016x}",
            channel=Channel.EMAIL,
            legal_basis=LegalBasis.VOLUNTARY,
            to="privacy@spokeo.example.test",
            subject="s",
            body="b",
        )

    async def cycle():
        first = await outbox.dispatch(action(1))
        _off(tmp_path)  # the owner presses "Turn off" on the Sending page
        second = await outbox.dispatch(action(2))
        return first, second

    first, second = asyncio.run(cycle())
    assert first.status is ActionStatus.SENT and len(transport.sent) == 1
    assert second.status is ActionStatus.HELD and second.status_reason == "sending is off"
    assert not outbox.sending_enabled


def test_turning_the_switch_off_mid_read_holds_the_next_confirmation_link(tmp_path):
    import asyncio

    from dbr.agents.inbox import LinkOpener
    from dbr.models import LinkStatus

    household_switch_on(tmp_path)
    opened = []
    marked = []

    class Client:
        async def open(self, url, domain):
            opened.append(url)
            return LinkStatus.OPENED, "ok"

    opener = LinkOpener(gate=_live(tmp_path, max_age=0), client=Client())
    url = "https://peoplefinder.example.test/confirm?t=1"

    async def read():
        first = await opener.open(url, "peoplefinder.example.test", before=lambda: marked.append(1))
        _off(tmp_path)
        second = await opener.open(
            url, "peoplefinder.example.test", before=lambda: marked.append(2)
        )
        return first, second

    first, second = asyncio.run(read())
    assert first[0] is LinkStatus.OPENED and second == (LinkStatus.HELD, "sending is off")
    assert opened == [url] and marked == [1]  # a held link is not marked as attempted


# --- the fingerprint covers mode, opt-ins, every template and the broker's address ------------


def _fp(household, brokers, stored=None):
    return fingerprint_for(household, brokers, stored)


def _catalog_with_opt_in():
    from dbr.models import Broker, BrokerKind

    return [
        Broker(
            id="alpha", name="Alpha", domain="alpha.test", kind=BrokerKind.PEOPLE_SEARCH,
            privacy_email="privacy@alpha.test",
        ),
        Broker(
            id="beta", name="Beta", domain="beta.test", kind=BrokerKind.PEOPLE_SEARCH,
            privacy_email="privacy@beta.test", default_off=True,
        ),
    ]  # fmt: skip


def test_letter_mode_changes_the_fingerprint():
    from dbr.models import LetterMode

    h, brokers = load_household(EXAMPLE), _catalog_with_opt_in()
    base = HouseholdSettings(household_id="example-family")
    direct = base.model_copy(update={"letter_mode": LetterMode.DIRECT})
    assert _fp(h, brokers, base) != _fp(h, brokers, direct)


def test_opting_in_to_a_default_off_broker_changes_the_fingerprint():
    h, brokers = load_household(EXAMPLE), _catalog_with_opt_in()
    base = HouseholdSettings(household_id="example-family")
    opted = base.model_copy(update={"enabled_brokers": ["beta"]})
    assert _fp(h, brokers, None) == _fp(h, brokers, base)  # no file: default-off brokers off
    assert _fp(h, brokers, base) != _fp(h, brokers, opted)
    assert _fp(h, brokers, base) != _fp(h, brokers[:1], base)


def test_a_brokers_address_changes_the_fingerprint():
    h, brokers = load_household(EXAMPLE), _catalog_with_opt_in()
    moved = [brokers[0].model_copy(update={"privacy_email": "other@alpha.test"}), brokers[1]]
    assert _fp(h, brokers) != _fp(h, moved)


@pytest.mark.parametrize(
    "name",
    [
        "_OPENERS", "CONFIRM", "FINAL_NOTICE_DAYS", "_GUARDIAN_OPENER",
    ],
)  # fmt: skip
def test_templates_change_the_fingerprint(monkeypatch, name):
    from dbr import letters
    from dbr.models import Consent

    base = load_household(EXAMPLE)
    va = Address(city="Riverton", state="VA")
    h = base.model_copy(
        update={
            "residence_state": "VA",
            "members": [
                base.member("parent-1").model_copy(update={"addresses": [va]}),
                base.member("child-1").model_copy(
                    update={"addresses": [va], "consent": Consent.GUARDIAN}
                ),
            ],
        }
    )
    if name == "_OPENERS":
        h = base  # the voluntary opener is the NC family's; a state law has its own opener
    brokers = _catalog_with_opt_in()
    before = _fp(h, brokers)
    value = getattr(letters, name)
    if isinstance(value, dict):
        value = {k: v + " (changed)" for k, v in value.items()}
    elif isinstance(value, int):
        value += 1
    else:
        value += " (changed)"
    monkeypatch.setattr(letters, name, value)
    assert _fp(h, brokers) != before


def test_direct_and_followup_templates_change_the_fingerprint(monkeypatch):
    from dbr import letters
    from dbr.models import LetterMode

    h, brokers = load_household(EXAMPLE), _catalog_with_opt_in()
    direct = HouseholdSettings(household_id="example-family", letter_mode=LetterMode.DIRECT)
    before_direct, before = _fp(h, brokers, direct), _fp(h, brokers)
    original = letters.compose_followup

    def changed(*a, **kw):
        action = original(*a, **kw)
        return action.model_copy(update={"body": action.body + "\nchanged"})

    monkeypatch.setattr("dbr.preview.compose_followup", changed)
    assert _fp(h, brokers) != before
    original_direct = letters.compose_direct

    def changed_direct(*a, **kw):
        action = original_direct(*a, **kw)
        return action.model_copy(update={"body": action.body + "\nchanged"})

    monkeypatch.setattr("dbr.preview.compose_direct", changed_direct)
    assert _fp(h, brokers, direct) != before_direct


def test_the_fingerprint_does_not_depend_on_the_date():
    import re

    from dbr.letters import LetterWording
    from dbr.preview import build_preview

    h, brokers = load_household(EXAMPLE), _catalog_with_opt_in()
    h = h.model_copy(update={"residence_state": "VA"})
    p = build_preview(h, brokers, {"beta"}, LetterWording())
    dates = {d for x in p.followups for d in re.findall(r"\d{1,2} [A-Z][a-z]+ \d{4}", x.body)}
    assert dates == {"1 January 2026", "15 February 2026"}
    assert p.version == build_preview(h, brokers, {"beta"}, LetterWording()).version


def test_the_preview_counts_default_off_brokers_and_shows_direct_letters():
    from dbr.letters import LetterWording
    from dbr.models import LetterMode
    from dbr.preview import build_preview

    h, brokers = load_household(EXAMPLE), _catalog_with_opt_in()
    matched = build_preview(h, brokers, {"beta"}, LetterWording())
    assert matched.default_off_count == 1 and matched.direct == []
    assert all(name != "Beta" for name, _ in matched.skipped_brokers)
    direct = build_preview(h, brokers, {"beta"}, LetterWording(), mode=LetterMode.DIRECT)
    assert {(x.person_id, x.broker_id) for x in direct.direct} == {
        ("parent-1", "alpha"),
        ("parent-2", "alpha"),
    }
    kinds = {x.kind.removesuffix(" (no page address)") for x in direct.followups}
    assert kinds == {"reminder", "answer_id", "answer_form", "answer_details",
                     "answer_refused", "relisted"}  # fmt: skip


def test_the_page_lines_of_reminder_final_notice_and_relisted_are_previewed_in_both_forms():
    from dbr.letters import LetterWording
    from dbr.preview import build_preview

    h = load_household(EXAMPLE).model_copy(update={"residence_state": "VA"})
    p = build_preview(h, _catalog_with_opt_in(), {"beta"}, LetterWording())
    for kind in ("reminder", "final_notice", "relisted"):
        mine = [x for x in p.followups if x.person_id == "parent-1" and x.kind.startswith(kind)]
        with_page = [x for x in mine if "- Page:" in x.body]
        without = [x for x in mine if "- Page:" not in x.body]
        assert with_page and without, kind
        assert all("(no page address)" in x.kind for x in without)
