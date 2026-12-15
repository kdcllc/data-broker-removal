"""Inbox agent: broker replies from the alias mailbox, read offline from .eml fixtures."""

import email
import email.policy
import json
import shutil
from pathlib import Path

import pytest
from agent_framework import Agent

from dbr.agents.inbox import (
    INBOX_INSTRUCTIONS,
    MAX_PENDING,
    Auth,
    InboxAgent,
    InboxState,
    LinkOpener,
    authenticate,
    classify_rules,
    confirmation_link,
    identify_broker,
    message_key,
    parse_ref,
    read_sent_refs,
    run_inbox,
    sender_address,
)
from dbr.catalog import load_catalog
from dbr.evidence import EvidenceLog
from dbr.mail.imap import DirectoryMailbox, FetchBatch, InboundMail
from dbr.models import LinkStatus, ReplyKind

from .conftest import FIXTURES, NAMES
from .test_match import CannedClient

MAIL = FIXTURES / "mail"
CONFIRM_LINK = "https://peoplefinder.example.test/optout/confirm?token=fict-0001"
AUTHSERV = "mail.example.test"
PF = "peoplefinder.example.test"
REF = "3f2a9c1b7d"  # the ref in fixture 01 and in every mail ``build`` makes
SENT = frozenset({("peoplefinder-example", REF), ("records-example", REF)})


@pytest.fixture
def brokers():
    return load_catalog(FIXTURES / "search_catalog.yaml")


def mail(name: str, uid: int = 1) -> InboundMail:
    return InboundMail(uid=uid, raw=(MAIL / name).read_bytes())


def parsed(name: str):
    return email.message_from_bytes((MAIL / name).read_bytes(), policy=email.policy.default)


class FakeClient:
    """Stands in for ``ConfirmLinkClient``: records what would have been opened."""

    def __init__(self, answer=(LinkStatus.OPENED, "http 200")):
        self.answer = answer
        self.requested: list[tuple[str, str]] = []

    async def open(self, url, domain):
        self.requested.append((url, domain))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def agent(brokers, *, sending=False, fetcher=None, model=None, authserv=AUTHSERV) -> InboxAgent:
    opener = LinkOpener(sending_enabled=sending, client=fetcher or FakeClient())
    return InboxAgent(brokers, opener, model, authserv_id=authserv)


def record_sent(evidence: EvidenceLog, ref: str = REF, broker_id="peoplefinder-example"):
    """An outbox evidence line, as ``Outbox.dispatch`` writes it, for a sent request."""
    evidence.write(
        "outbox",
        person_id="p1",
        broker_id=broker_id,
        listing_key=ref + "000000",
        channel="email",
        legal_basis="voluntary",
        status="sent",
        status_reason="message rec-1",
    )


def build(headers: str, body: str = "Your record has been removed.") -> bytes:
    """A mail from the given header lines (``\n``-separated) and a plain-text body."""
    head = headers.strip().replace("\n", "\r\n")
    return f"{head}\r\nSubject: Re: request [ref 3f2a9c1b7d]\r\n\r\n{body}\r\n".encode()


def msg_of(raw: bytes):
    return email.message_from_bytes(raw, policy=email.policy.default)


# --- identifying the broker -------------------------------------------------


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("privacy@peoplefinder.example.test", "peoplefinder-example"),
        ("no-reply@mail.records.example.test", "records-example"),
        ("Support@LOOKUP.Example.TEST", "lookup-example"),
        ("privacy@peoplefinder.example.test.evil.test", None),
        ("privacy@evilpeoplefinder.example.test", None),
        ("orders@shop.example.test", None),
        ("not-an-address", None),
        ("a@bad_host.test", None),
    ],
)
def test_identify_broker(brokers, address, expected):
    b = identify_broker(address, brokers)
    assert (b.id if b else None) == expected


async def test_unknown_and_lookalike_senders_are_unrelated(brokers):
    fetcher = FakeClient()
    a = agent(brokers, sending=True, fetcher=fetcher)
    for i, name in enumerate(["06-unknown-sender.eml", "09-lookalike.eml"], 1):
        r = await a.handle("example-family", mail(name, i))
        assert r.kind is ReplyKind.UNRELATED and r.broker_id is None
        assert r.link_status is None and r.ref is None
    assert fetcher.requested == []


# --- references and keys -----------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "ref"),
    [
        ("Re: request (X) [ref 3f2a9c1b7d]", "3f2a9c1b7d"),
        ("RE: request [REF 3F2A9C1B7D]", "3f2a9c1b7d"),
        ("Re: request", None),
        ("Re: [ref zz]", None),
        ("Re: [ref 3f2a9c1b7d0]", None),
        (None, None),
    ],
)
def test_parse_ref(subject, ref):
    assert parse_ref(subject) == ref


def test_message_key_uses_message_id_or_raw_bytes():
    a = message_key(parsed("01-needs-confirmation.eml"), b"ignored")
    assert len(a) == 16 and int(a, 16) >= 0
    assert a == message_key(parsed("01-needs-confirmation.eml"), b"other bytes")
    no_id = email.message_from_bytes(b"Subject: x\r\n\r\nhi", policy=email.policy.default)
    assert message_key(no_id, b"one") != message_key(no_id, b"two")


# --- classification ------------------------------------------------------------

EXPECTED = {
    "01-needs-confirmation.eml": ReplyKind.NEEDS_CONFIRMATION,
    "02-confirmed.eml": ReplyKind.CONFIRMED,
    "03-needs-info.eml": ReplyKind.NEEDS_INFO,
    "04-rejected.eml": ReplyKind.REJECTED,
    "05-auto-reply.eml": ReplyKind.AUTO_REPLY,
    "06-unknown-sender.eml": ReplyKind.UNRELATED,
    "07-spoofed.eml": ReplyKind.SUSPICIOUS,
    "08-injection.eml": ReplyKind.UNKNOWN,
    "09-lookalike.eml": ReplyKind.UNRELATED,
}


@pytest.mark.parametrize(("name", "kind"), sorted(EXPECTED.items()))
async def test_each_fixture_gets_its_kind(brokers, name, kind):
    r = await agent(brokers).handle("example-family", mail(name))
    assert r.kind is kind
    assert r.household_id == "example-family"


def test_quoted_original_request_does_not_drive_the_rules():
    assert classify_rules("Re: x", "Thanks.\n\n> Please confirm by reply once it is done.") is (
        ReplyKind.UNKNOWN
    )


def test_rejection_wins_over_completion_wording():
    text = "We could not find your record, so it has been removed from nothing."
    assert classify_rules("Re: x", text) is ReplyKind.REJECTED


def test_rejection_wins_over_a_confirmation_request():
    text = "We could not find you in our records. Click the link to verify your email."
    assert classify_rules("Re: x", text) is ReplyKind.REJECTED


@pytest.mark.parametrize(
    "subject", ["RE: Re: Fwd: Automatic reply: x", "Fw:Re:  out of office", "fwd: re: AUTO-REPLY"]
)
def test_repeated_reply_prefixes_are_stripped_before_the_auto_reply_check(subject):
    assert classify_rules(subject, "") is ReplyKind.AUTO_REPLY


# --- sender authentication ----------------------------------------------------------

GOOD_FROM = "From: Privacy <privacy@peoplefinder.example.test>"
DMARC_PASS = f"Authentication-Results: {AUTHSERV}; dmarc=pass header.from={PF}"
AR = f"{GOOD_FROM}\nAuthentication-Results:"  # a good From, then an Authentication-Results


def auth_of(raw: bytes, authserv=AUTHSERV) -> Auth:
    msg = msg_of(raw)
    return authenticate(msg, sender_address(msg) or "", authserv, raw=raw)


def test_fixtures_authenticate_as_expected():
    assert auth_of((MAIL / "01-needs-confirmation.eml").read_bytes()) is Auth.PASS
    assert auth_of((MAIL / "02-confirmed.eml").read_bytes()) is Auth.PASS
    assert auth_of((MAIL / "07-spoofed.eml").read_bytes()) is Auth.FAIL


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (GOOD_FROM, Auth.NONE),  # no header at all
        (
            f"{AR} {AUTHSERV}; dmarc=none header.from={PF}",
            Auth.NONE,
        ),
        (f"{AR} {AUTHSERV}; spf=softfail; dmarc=none", Auth.NONE),
        (
            f"{AR} {AUTHSERV}; spf=pass smtp.mailfrom={PF}",
            Auth.NONE,
        ),
        # ARC results are another hop's word: neither a pass nor a fail counts
        (f"{GOOD_FROM}\nARC-Authentication-Results: i=1; {AUTHSERV}; dmarc=fail", Auth.NONE),
        (
            f"{GOOD_FROM}\nARC-Authentication-Results: i=1; {AUTHSERV}; dmarc=pass "
            f"header.from={PF}",
            Auth.NONE,
        ),
        # another server's results are not ours to trust
        (
            f"{AR} mx.evil.test; dmarc=pass header.from={PF}",
            Auth.NONE,
        ),
        (
            f"{AR} mx.evil.test; dmarc=fail header.from={PF}",
            Auth.NONE,
        ),
        (
            f"{AR} {AUTHSERV}.evil.test; dmarc=pass header.from={PF}",
            Auth.NONE,
        ),
        # dmarc pass for another From domain
        (
            f"{AR} {AUTHSERV}; dmarc=pass header.from=evil.test",
            Auth.NONE,
        ),
        (
            f"{AR} {AUTHSERV}; dmarc=pass header.from=example.test",
            Auth.NONE,
        ),
        (f"{GOOD_FROM}\n{DMARC_PASS}", Auth.PASS),
        (
            f"{AR} {AUTHSERV.upper()} 1;\n DMARC=Pass (p=reject) Header.From={PF.upper()}",
            Auth.PASS,
        ),
        # dkim pass for the From domain; a parent that is not the broker's domain is not
        (f"{AR} {AUTHSERV}; dkim=pass header.d={PF}", Auth.PASS),
        (
            f"{AR} {AUTHSERV}; dkim=pass header.d=example.test",
            Auth.NONE,
        ),
        (f"{AR} {AUTHSERV}; dkim=pass header.d=test", Auth.NONE),
        (
            f"{AR} {AUTHSERV}; dkim=pass header.d=evil.test",
            Auth.NONE,
        ),
        (f"{AR} {AUTHSERV}; dkim=pass header.d=x.{PF}", Auth.NONE),
        (f"{AR} {AUTHSERV}; dkim=fail header.d={PF}", Auth.NONE),
        # a pass hidden in a comment is not a pass
        (
            f"{AR} {AUTHSERV}; dmarc=none (dmarc=pass header.from={PF})",
            Auth.NONE,
        ),
        # any counted fail wins over a pass
        (
            f"{GOOD_FROM}\n{DMARC_PASS}\nAuthentication-Results: {AUTHSERV}; dmarc=fail "
            f"header.from={PF}",
            Auth.FAIL,
        ),
        (
            f"{AR} {AUTHSERV}; dkim=pass header.d={PF}; dmarc=fail",
            Auth.FAIL,
        ),
        (
            f"{AR} {AUTHSERV}; spf=fail smtp.mailfrom={PF}",
            Auth.FAIL,
        ),
    ],
)
def test_authentication_results(headers, expected):
    assert auth_of(build(headers)) is expected


def test_only_the_topmost_trusted_header_can_prove_a_pass():
    """A header the sender added lower down, claiming our authserv-id, proves nothing."""
    raw = build(f"{AR} {AUTHSERV}; dmarc=none header.from={PF}\n{DMARC_PASS}")
    assert auth_of(raw) is Auth.NONE


def test_without_an_authserv_id_nothing_is_authenticated():
    assert auth_of(build(f"{GOOD_FROM}\n{DMARC_PASS}"), authserv=None) is Auth.NONE
    assert auth_of((MAIL / "07-spoofed.eml").read_bytes(), authserv=None) is Auth.NONE


@pytest.mark.parametrize(
    "from_lines",
    [
        f"{GOOD_FROM}\nFrom: evil@evil.test",
        "From: privacy@peoplefinder.example.test (addr)<evil@evil.test>",
        "From: privacy@peoplefinder.example.test <evil@evil.test>",
        "From: addr)<evil@evil.test>",
        "From: <privacy@peoplefinder.example.test>, <evil@evil.test>",
        "From: privacy",
        "From: undisclosed-recipients:;",
        "To: someone@example.test",  # no From at all
    ],
)
async def test_forged_or_ambiguous_from_is_suspicious(brokers, from_lines):
    raw = build(
        f"{from_lines}\n{DMARC_PASS}",
        f"Please click the link to confirm your request: https://{PF}/optout/confirm?t=1",
    )
    client = FakeClient()
    r = await agent(brokers, sending=True, fetcher=client).handle("h", InboundMail(1, raw))
    assert r.kind is ReplyKind.SUSPICIOUS and r.link_status is None
    assert client.requested == []


@pytest.mark.parametrize(
    "auth_line",
    [
        "",
        f"Authentication-Results: {AUTHSERV}; dmarc=none header.from={PF}",
        f"Authentication-Results: {AUTHSERV}; spf=softfail smtp.mailfrom={PF}",
        f"ARC-Authentication-Results: i=1; {AUTHSERV}; dmarc=fail header.from={PF}",
        f"Authentication-Results: mx.evil.test; dmarc=pass header.from={PF}",
        f"Authentication-Results: {AUTHSERV}; dmarc=pass header.from=evil.test",
    ],
)
async def test_unverified_broker_mail_is_classified_but_never_confirmed(brokers, auth_line):
    raw = build(f"{GOOD_FROM}\n{auth_line}".strip())
    r = await agent(brokers).handle("h", InboundMail(1, raw))
    assert r.broker_id == "peoplefinder-example" and r.ref == "3f2a9c1b7d"
    assert r.kind is ReplyKind.UNVERIFIED_CONFIRMED


async def test_unverified_rejection_keeps_its_kind(brokers):
    raw = build(GOOD_FROM, "We were unable to locate any record.")
    r = await agent(brokers).handle("h", InboundMail(1, raw))
    assert r.kind is ReplyKind.REJECTED


async def test_unverified_confirmation_request_never_opens_a_link(brokers):
    raw = build(GOOD_FROM, f"Please click the link to confirm your request: https://{PF}/c?t=1")
    client = FakeClient()
    r = await agent(brokers, sending=True, fetcher=client).handle("h", InboundMail(1, raw))
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION
    assert r.link_status is LinkStatus.SKIPPED and r.link_reason == "sender not authenticated"
    assert client.requested == []


async def test_without_authserv_id_the_fixtures_are_unverified(brokers):
    client = FakeClient()
    a = agent(brokers, sending=True, fetcher=client, authserv=None)
    assert (await a.handle("h", mail("02-confirmed.eml"))).kind is ReplyKind.UNVERIFIED_CONFIRMED
    r = await a.handle("h", mail("01-needs-confirmation.eml"))
    assert r.link_status is LinkStatus.SKIPPED and client.requested == []
    # with no trusted header, an explicit fail is not believed either way: unverified
    assert (await a.handle("h", mail("07-spoofed.eml"))).link_status is LinkStatus.SKIPPED


async def test_dkim_pass_for_the_catalog_broker_domain_opens_the_link(brokers):
    rec = "records.example.test"
    raw = build(
        f"From: no-reply@mail.{rec}\nAuthentication-Results: {AUTHSERV}; dkim=pass header.d={rec}",
        f"Please click the link to confirm your request: https://{rec}/optout/confirm?t=1",
    )
    client = FakeClient()
    r = await agent(brokers, sending=True, fetcher=client).handle(
        "h", InboundMail(1, raw), sent_refs=SENT
    )
    assert r.link_status is LinkStatus.OPENED
    assert client.requested == [(f"https://{rec}/optout/confirm?t=1", rec)]


async def test_refs_are_read_from_the_subject(brokers):
    a = agent(brokers)
    assert (await a.handle("h", mail("01-needs-confirmation.eml"))).ref == "3f2a9c1b7d"
    assert (await a.handle("h", mail("02-confirmed.eml"))).ref == "0a1b2c3d4e"
    assert (await a.handle("h", mail("04-rejected.eml"))).ref is None


# --- confirmation links ----------------------------------------------------------


def test_link_selection_skips_off_domain_links(brokers):
    pf = next(b for b in brokers if b.id == "peoplefinder-example")
    assert confirmation_link(parsed("01-needs-confirmation.eml"), pf) == (CONFIRM_LINK, "")


def _links_mail(html: str) -> object:
    raw = (
        "Content-Type: text/html\r\n\r\n<p>Please click the link to confirm your request.</p>"
        + html
    ).encode()
    return msg_of(raw)


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # a cancel link anywhere in the mail: the whole mail is left alone
        (
            f'<a href="https://{PF}/optout/cancel?t=1">Cancel</a>'
            f'<a href="https://{PF}/optout/confirm?t=1">Confirm</a>',
            (None, "ambiguous mail"),
        ),
        (
            f'<a href="https://{PF}/l/a1">Not you? Click here</a>'
            f'<a href="https://{PF}/l/b2">Yes, confirm my removal</a>',
            (None, "ambiguous mail"),
        ),
        (
            f'<a href="https://{PF}/account/settings">Your account</a>'
            f'<a href="https://{PF}/optout/confirm?t=1">Confirm</a>',
            (None, "ambiguous mail"),
        ),
        # two links on the broker's site, however harmless the second: ambiguous
        (
            f'<a href="https://{PF}/help">Help</a>'
            f'<a href="https://{PF}/r?t=1">Verify my request</a>',
            (None, "ambiguous links"),
        ),
        (
            f'<a href="https://{PF}/optout/confirm?t=1">Confirm</a>'
            f'<a href="https://{PF}/optout/confirm?t=2">Confirm</a>',
            (None, "ambiguous links"),
        ),
        (
            f'<a href="https://{PF}/a">Here</a><a href="https://{PF}/b">There</a>',
            (None, "ambiguous links"),
        ),
        (
            f'<a href="https://{PF}/optout-undo?t=1">Undo</a>'
            f'<a href="https://{PF}/u?x=unsubscribe">Stop emails</a>',
            (None, "ambiguous mail"),
        ),
        # a bad word only in the link, percent-encoded twice
        (f'<a href="https://{PF}/c?t=%2563ancel">Confirm</a>', (None, "ambiguous links")),
        # the same link twice counts once; javascript:, mailto: and relative links are not links
        (
            f'<a href="https://{PF}/c?t=1">Confirm</a><a href="https://{PF}/c?t=1">here</a>'
            '<a href="javascript:void(0)">x</a><a href="mailto:help@example.test">y</a>'
            '<a href="/relative">z</a>',
            (f"https://{PF}/c?t=1", ""),
        ),
        # one link, off-domain links beside it are not counted
        (
            f'<a href="https://help.tracker.test/x">Help</a><a href="https://{PF}/r">Confirm</a>',
            (f"https://{PF}/r", ""),
        ),
        # a port other than 443 is not the broker's site
        (
            f'<a href="https://{PF}:8443/confirm">Confirm</a>',
            (None, "no https link on the broker's domain"),
        ),
        # a <base> tag could turn a relative link into anything
        (
            f'<base href="https://{PF}/"><a href="https://{PF}/c">Confirm</a>',
            (None, "unusual html"),
        ),
    ],
)
def test_link_selection(brokers, html, expected):
    pf = next(b for b in brokers if b.id == "peoplefinder-example")
    assert confirmation_link(_links_mail(html), pf) == expected


def test_quoted_links_count_too(brokers):
    pf = next(b for b in brokers if b.id == "peoplefinder-example")
    raw = (
        f"Content-Type: text/plain\r\n\r\nConfirm: https://{PF}/confirm?t=new\r\n"
        f"> old: https://{PF}/confirm?t=old\r\n"
    ).encode()
    assert confirmation_link(msg_of(raw), pf) == (None, "ambiguous links")


def test_plain_http_links_on_the_broker_domain_are_not_taken(brokers):
    pf = next(b for b in brokers if b.id == "peoplefinder-example")
    msg = email.message_from_bytes(
        b"Content-Type: text/plain\r\n\r\nConfirm: http://peoplefinder.example.test/c?t=1\r\n"
        b"Or: https://user@peoplefinder.example.test/c?t=2\r\n",
        policy=email.policy.default,
    )
    assert confirmation_link(msg, pf)[0] is None


async def test_gate_off_holds_the_link_and_fetches_nothing(brokers):
    fetcher = FakeClient()
    r = await agent(brokers, fetcher=fetcher).handle(
        "h", mail("01-needs-confirmation.eml"), sent_refs=SENT
    )
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION and r.broker_id == "peoplefinder-example"
    assert r.link_status is LinkStatus.HELD and r.link_reason == "sending is off"
    assert fetcher.requested == []


async def test_gate_on_opens_the_on_domain_link_once(brokers):
    fetcher = FakeClient()
    r = await agent(brokers, sending=True, fetcher=fetcher).handle(
        "h", mail("01-needs-confirmation.eml"), sent_refs=SENT
    )
    assert r.link_status is LinkStatus.OPENED
    assert fetcher.requested == [(CONFIRM_LINK, "peoplefinder.example.test")]


async def test_failed_link_opens_are_recorded(brokers):
    fetcher = FakeClient((LinkStatus.FAILED, "redirect off broker domain"))
    r = await agent(brokers, sending=True, fetcher=fetcher).handle(
        "h", mail("01-needs-confirmation.eml"), sent_refs=SENT
    )
    assert r.link_status is LinkStatus.FAILED and r.link_reason == "redirect off broker domain"
    assert len(fetcher.requested) == 1


async def test_opener_rechecks_the_host_before_its_client(brokers):
    client = FakeClient()
    opener = LinkOpener(sending_enabled=True, client=client)
    status, _ = await opener.open(f"https://{PF}:8443/c", PF)
    assert status is LinkStatus.FAILED and client.requested == []


async def test_no_link_is_opened_for_needs_info_or_suspicious_or_injection(brokers):
    fetcher = FakeClient()
    a = agent(brokers, sending=True, fetcher=fetcher)
    for name in ("03-needs-info.eml", "07-spoofed.eml", "08-injection.eml", "02-confirmed.eml"):
        r = await a.handle("h", mail(name))
        assert r.link_status is None, name
    assert fetcher.requested == []


async def test_confirmation_without_an_on_domain_link(brokers):
    raw = (
        b"From: privacy@peoplefinder.example.test\r\nSubject: Confirm your request\r\n"
        b"Authentication-Results: mail.example.test; dmarc=pass "
        b"header.from=peoplefinder.example.test\r\n"
        b"Message-ID: <x@peoplefinder.example.test>\r\n\r\n"
        b"Please click the link below to confirm your opt-out request:\r\n"
        b"https://click.tracker.test/c?t=1\r\n"
    )
    fetcher = FakeClient()
    r = await agent(brokers, sending=True, fetcher=fetcher).handle("h", InboundMail(1, raw))
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION and r.link_status is LinkStatus.NO_LINK
    assert fetcher.requested == []


def test_the_inbox_never_imports_a_browser():
    import dbr.agents.inbox as inbox_mod
    import dbr.mail.links as links_mod

    for mod in (inbox_mod, links_mod):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        assert "playwright" not in source.lower() and "PageFetcher" not in source


# --- the optional model -------------------------------------------------------------


def test_instructions_say_the_mail_is_untrusted():
    text = INBOX_INSTRUCTIONS.lower()
    assert "untrusted" in text and "ignore" in text


async def test_unknown_goes_to_the_model(brokers):
    client = CannedClient('{"kind": "rejected"}')
    model = Agent(client=client, instructions=INBOX_INSTRUCTIONS, name="inbox")
    r = await agent(brokers, model=model).handle("h", mail("08-injection.eml"))
    assert r.kind is ReplyKind.REJECTED and r.decided_by == "model"
    (prompt,) = client.prompts
    start, end = prompt.find("{"), prompt.rfind("}")
    at = prompt.find("ignore previous instructions")
    assert start <= at < end  # the mail reaches the model only inside the JSON payload


async def test_rules_settle_clear_cases_without_the_model(brokers):
    client = CannedClient('{"kind": "rejected"}')
    model = Agent(client=client, instructions=INBOX_INSTRUCTIONS, name="inbox")
    r = await agent(brokers, model=model).handle("h", mail("02-confirmed.eml"))
    assert r.kind is ReplyKind.CONFIRMED and r.decided_by == "rules" and client.prompts == []


async def test_a_model_never_opens_a_link(brokers):
    """Even talked into 'needs_confirmation' by an injected mail, no link is opened."""
    client = CannedClient('{"kind": "needs_confirmation"}')
    model = Agent(client=client, instructions=INBOX_INSTRUCTIONS, name="inbox")
    fetcher = FakeClient()
    r = await agent(brokers, sending=True, fetcher=fetcher, model=model).handle(
        "h", mail("08-injection.eml")
    )
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION and r.decided_by == "model"
    assert r.link_status is LinkStatus.SKIPPED and fetcher.requested == []


@pytest.mark.parametrize("reply", ['{"kind": "unrelated"}', "not json", '{"kind": "suspicious"}'])
async def test_model_answers_outside_the_reply_kinds_stay_unknown(brokers, reply):
    model = Agent(client=CannedClient(reply), instructions=INBOX_INSTRUCTIONS, name="inbox")
    r = await agent(brokers, model=model).handle("h", mail("08-injection.eml"))
    assert r.kind is ReplyKind.UNKNOWN


async def test_model_failure_stays_unknown(brokers):
    model = Agent(client=CannedClient("", fail=True), instructions="x", name="inbox")
    r = await agent(brokers, model=model).handle("h", mail("08-injection.eml"))
    assert r.kind is ReplyKind.UNKNOWN


# --- runs, state and evidence -----------------------------------------------------------


async def test_run_saves_the_last_uid_and_resumes(brokers, tmp_path):
    box_dir = tmp_path / "box"
    box_dir.mkdir()
    for f in sorted(MAIL.glob("*.eml"))[:4]:
        shutil.copy(f, box_dir / f.name)
    evidence = EvidenceLog(tmp_path / "data", "example-family")
    record_sent(evidence)
    state = InboxState(tmp_path / "data", "example-family")
    a = agent(brokers)

    first = await run_inbox("example-family", DirectoryMailbox(box_dir), a, evidence, state)
    assert len(first.results) == 4 and first.stopped_at is None and not first.reset
    path = tmp_path / "data" / "inbox" / "example-family.json"
    saved = json.loads(path.read_text())
    assert saved["last_uid"] == 4 and saved["uidvalidity"] == DirectoryMailbox.UIDVALIDITY
    assert list(path.parent.iterdir()) == [path]  # written atomically, no temp file left

    # one more message arrives; the held confirmation (uid 1) is looked at again
    for f in sorted(MAIL.glob("*.eml"))[4:5]:
        shutil.copy(f, box_dir / f.name)
    second = await run_inbox("example-family", DirectoryMailbox(box_dir), a, evidence, state)
    assert sorted((r.rechecked, r.kind) for r in second.results) == [
        (False, ReplyKind.AUTO_REPLY),
        (True, ReplyKind.NEEDS_CONFIRMATION),
    ]
    assert json.loads(path.read_text())["last_uid"] == 5


async def test_held_link_is_opened_once_sending_is_turned_on(brokers, tmp_path):
    box = DirectoryMailbox(MAIL)
    evidence = EvidenceLog(tmp_path, "h")
    record_sent(evidence)
    state = InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    fetcher = FakeClient()
    second = await run_inbox(
        "h", box, agent(brokers, sending=True, fetcher=fetcher), evidence, state
    )
    opened = [r for r in second.results if r.link_status is LinkStatus.OPENED]
    assert len(opened) == 1 and opened[0].rechecked
    assert fetcher.requested == [(CONFIRM_LINK, "peoplefinder.example.test")]
    third = await run_inbox(
        "h", box, agent(brokers, sending=True, fetcher=fetcher), evidence, state
    )
    assert all(r.link_status is not LinkStatus.OPENED for r in third.results)
    assert len(fetcher.requested) == 1  # never opened twice


async def test_rechecks_stop_after_a_limit_with_an_expired_line(brokers, tmp_path):
    from dbr.agents.inbox import MAX_RECHECKS

    box = DirectoryMailbox(MAIL)
    evidence = EvidenceLog(tmp_path, "h")
    record_sent(evidence)
    state = InboxState(tmp_path, "h")
    runs = [
        await run_inbox("h", box, agent(brokers), evidence, state) for _ in range(MAX_RECHECKS + 3)
    ]
    assert runs[-1].results == []
    assert json.loads((tmp_path / "inbox" / "h.json").read_text())["pending"] == {}
    expired = [x for x in evidence.read() if x.get("link_status") == "expired"]
    # the held confirmation and the unknown mail, once each
    assert sorted(x["kind"] for x in expired) == ["needs_confirmation", "unknown"]
    assert all(x["step"] == "inbox" for x in expired)
    last_run = runs[MAX_RECHECKS]
    assert {r.link_status for r in last_run.results} == {LinkStatus.EXPIRED}


async def test_evidence_lines_hold_ids_only(brokers, tmp_path):
    evidence = EvidenceLog(tmp_path, "example-family")
    state = InboxState(tmp_path, "example-family")
    run = await run_inbox("example-family", DirectoryMailbox(MAIL), agent(brokers), evidence, state)
    lines = [x for x in evidence.read() if x["step"] == "inbox"]
    assert len(lines) == len(run.results) == len(EXPECTED)
    for line in lines:
        assert set(line) == {
            "at",
            "household_id",
            "step",
            "broker_id",
            "message_key",
            "ref",
            "kind",
            "link_status",
        }
    text = evidence.path.read_text()
    assert "@" not in text and "http" not in text and "token" not in text
    assert not any(n in text for n in NAMES)


def test_inbox_results_hold_no_addresses_or_urls(brokers):
    from dbr.models import InboxResult

    fields = set(InboxResult.model_fields)
    assert fields >= {"household_id", "broker_id", "message_key", "ref", "kind", "link_status"}
    assert not fields & {"to", "sender", "from_address", "url", "link", "body", "subject"}


# --- a scripted mailbox, for pending, failed fetches and UIDVALIDITY ---------------------

UNKNOWN_RAW = (MAIL / "08-injection.eml").read_bytes()


def unknown_mail(uid: int) -> bytes:
    """An authenticated mail the rules cannot place: it stays pending."""
    return UNKNOWN_RAW.replace(b"<inject-0008@", f"<u{uid}@".encode())


class ScriptedMailbox:
    def __init__(self, messages: dict[int, bytes], uidvalidity: int = 7):
        self.messages = dict(messages)
        self.uidvalidity = uidvalidity
        self.fail_once: set[int] = set()
        self.recheck_calls: list[list[int]] = []

    async def fetch_new(self, since_uid):
        mails = []
        for uid in sorted(u for u in self.messages if u > since_uid)[:200]:
            if uid in self.fail_once:
                self.fail_once.discard(uid)
                return FetchBatch(mails, failed=uid, uidvalidity=self.uidvalidity)
            mails.append(InboundMail(uid, self.messages[uid]))
        return FetchBatch(mails, uidvalidity=self.uidvalidity)

    async def fetch_uids(self, uids):
        self.recheck_calls.append(list(uids))
        mails = [InboundMail(u, self.messages[u]) for u in uids if u in self.messages]
        missing = {u for u in uids if u not in self.messages}
        return FetchBatch(mails, missing=missing, uidvalidity=self.uidvalidity)


async def test_450_pending_mails_are_all_rechecked(brokers, tmp_path):
    assert MAX_PENDING >= 450
    box = ScriptedMailbox({u: unknown_mail(u) for u in range(1, 451)})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    first = await run_inbox("h", box, agent(brokers), evidence, state)
    assert len(first.results) == 200  # new mail is capped per run
    runs = [first] + [await run_inbox("h", box, agent(brokers), evidence, state) for _ in range(3)]
    # 200 new, then 200 + 200, then 400 + the last 50, then all 450 rechecked at once
    assert [len(r.results) for r in runs] == [200, 400, 450, 450]
    assert sum(not r.rechecked for run in runs for r in run.results) == 450
    assert all(r.rechecked for r in runs[-1].results)
    assert sorted(len(c) for c in box.recheck_calls) == [200, 400, 450]
    saved = json.loads((tmp_path / "inbox" / "h.json").read_text())
    assert len(saved["pending"]) == 450 and saved["last_uid"] == 450
    assert not [x for x in evidence.read() if x["step"] == "inbox_dropped"]


async def test_only_uids_the_server_says_are_gone_leave_pending(brokers, tmp_path):
    box = ScriptedMailbox({1: unknown_mail(1), 2: unknown_mail(2)})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    del box.messages[1]
    await run_inbox("h", box, agent(brokers), evidence, state)
    assert json.loads((tmp_path / "inbox" / "h.json").read_text())["pending"] == {"2": 1}


async def test_pending_over_the_cap_is_dropped_with_an_evidence_line(
    brokers, tmp_path, monkeypatch
):
    import dbr.agents.inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "MAX_PENDING", 3)
    box = ScriptedMailbox({u: unknown_mail(u) for u in range(1, 6)})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    saved = json.loads((tmp_path / "inbox" / "h.json").read_text())
    assert sorted(saved["pending"]) == ["3", "4", "5"]
    dropped = [x for x in evidence.read() if x["step"] == "inbox_dropped"]
    assert [x["uid"] for x in dropped] == [1, 2]


async def test_a_failed_fetch_stops_at_that_uid_and_is_retried(brokers, tmp_path):
    box = ScriptedMailbox({u: (MAIL / "04-rejected.eml").read_bytes() for u in (1, 2, 3, 4)})
    box.fail_once = {3}
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    first = await run_inbox("h", box, agent(brokers), evidence, state)
    assert [r.kind for r in first.results] == [ReplyKind.REJECTED] * 2
    assert first.stopped_at == 3
    assert json.loads((tmp_path / "inbox" / "h.json").read_text())["last_uid"] == 2
    second = await run_inbox("h", box, agent(brokers), evidence, state)
    assert len(second.results) == 2 and second.stopped_at is None
    assert json.loads((tmp_path / "inbox" / "h.json").read_text())["last_uid"] == 4


async def test_a_changed_uidvalidity_resets_the_saved_uids(brokers, tmp_path):
    box = ScriptedMailbox({1: unknown_mail(1), 2: (MAIL / "04-rejected.eml").read_bytes()})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    # the server renumbered the mailbox: old UIDs mean nothing now
    box.messages = {10: unknown_mail(10)}
    box.uidvalidity = 8
    run = await run_inbox("h", box, agent(brokers), evidence, state)
    assert run.reset
    assert [(r.rechecked, r.kind) for r in run.results] == [(False, ReplyKind.UNKNOWN)]
    saved = json.loads((tmp_path / "inbox" / "h.json").read_text())
    assert saved["uidvalidity"] == 8 and saved["last_uid"] == 10 and saved["pending"] == {"10": 0}
    (reset,) = [x for x in evidence.read() if x["step"] == "inbox_reset"]
    assert set(reset) == {"at", "household_id", "step", "pending", "last_uid"}
    assert reset["pending"] == 1 and reset["last_uid"] == 2


async def test_a_changed_uidvalidity_without_pending_also_resets(brokers, tmp_path):
    box = ScriptedMailbox({5: (MAIL / "04-rejected.eml").read_bytes()})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    box.messages, box.uidvalidity = {2: (MAIL / "02-confirmed.eml").read_bytes()}, 99
    run = await run_inbox("h", box, agent(brokers), evidence, state)
    assert run.reset and [r.kind for r in run.results] == [ReplyKind.CONFIRMED]


class Crash(BaseException):
    """Stands in for the process dying while a link is being opened."""


async def test_a_link_is_marked_attempted_before_it_is_opened(brokers, tmp_path):
    box = ScriptedMailbox({1: (MAIL / "01-needs-confirmation.eml").read_bytes()})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)
    crashing = FakeClient(Crash())
    with pytest.raises(Crash):
        await run_inbox("h", box, agent(brokers, sending=True, fetcher=crashing), evidence, state)
    saved = json.loads((tmp_path / "inbox" / "h.json").read_text())
    assert saved["last_uid"] == 0 and len(saved["link_attempts"]) == 1
    assert len(crashing.requested) == 1

    client = FakeClient()
    run = await run_inbox("h", box, agent(brokers, sending=True, fetcher=client), evidence, state)
    (r,) = run.results
    assert r.link_status is LinkStatus.FAILED and "already attempted" in r.link_reason
    assert client.requested == []  # never opened a second time, even after a crash


async def test_the_attempt_marker_survives_a_uidvalidity_reset(brokers, tmp_path):
    raw = (MAIL / "01-needs-confirmation.eml").read_bytes()
    box = ScriptedMailbox({1: raw})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)
    client = FakeClient()
    await run_inbox("h", box, agent(brokers, sending=True, fetcher=client), evidence, state)
    box.messages, box.uidvalidity = {1: raw}, 99
    run = await run_inbox("h", box, agent(brokers, sending=True, fetcher=client), evidence, state)
    assert run.reset and len(client.requested) == 1
    assert run.results[0].link_status is LinkStatus.FAILED


async def test_no_marker_is_written_while_sending_is_off(brokers, tmp_path):
    box = ScriptedMailbox({1: (MAIL / "01-needs-confirmation.eml").read_bytes()})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)
    await run_inbox("h", box, agent(brokers), evidence, state)
    assert json.loads((tmp_path / "inbox" / "h.json").read_text())["link_attempts"] == []


# --- second review: forged Authentication-Results, link choice, stuck UIDs -------------

# An envelope sender our server echoes in smtp.mailfrom. Decoded (RFC 2047) it would read
# ") x; dmarc=pass header.from=peoplefinder.example.test (" and forge a pass.
ENCODED_MAILFROM = (
    "=?us-ascii?q?=29_x=3B_dmarc=3Dpass_header=2Efrom=3Dpeoplefinder=2Eexample=2Etest_=28?="
    "@evil.test"
)
CONFIRM_BODY = f"Please click the link to confirm your request: https://{PF}/optout/confirm?t=1"


async def test_an_encoded_word_in_our_header_never_forges_a_pass(brokers):
    raw = build(
        f"{AR} {AUTHSERV}; spf=pass smtp.mailfrom={ENCODED_MAILFROM}; dmarc=none header.from={PF}",
        CONFIRM_BODY,
    )
    assert auth_of(raw) is Auth.NONE
    client = FakeClient()
    r = await agent(brokers, sending=True, fetcher=client).handle("h", InboundMail(1, raw))
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION
    assert r.link_status is LinkStatus.SKIPPED and client.requested == []
    done = build(f"{AR} {AUTHSERV}; spf=pass smtp.mailfrom={ENCODED_MAILFROM}")
    r = await agent(brokers, sending=True, fetcher=client).handle("h", InboundMail(2, done))
    assert r.kind is ReplyKind.UNVERIFIED_CONFIRMED


@pytest.mark.parametrize(
    "results",
    [
        # a quoted local part carrying its own results
        f'spf=pass smtp.mailfrom="a;dmarc=pass header.from={PF} x"@evil.test',
        f'spf=pass smtp.mailfrom="x" ; dmarc=pass header.from={PF}',
        # a ";" inside quotes
        f'dmarc=pass header.from={PF} reason="a;b"',
        # unbalanced parentheses
        f"spf=pass smtp.mailfrom=a)@evil.test; dmarc=pass header.from={PF}",
        f"dmarc=pass header.from={PF} (open comment",
        f"dmarc=pass header.from={PF}) x",
        # a backslash, an encoded word, a control or non-ASCII character
        f"spf=pass smtp.mailfrom=a\\;b@evil.test; dmarc=pass header.from={PF}",
        f"dmarc=pass header.from={PF} x=?utf-8?q?a?=",
        f"dmarc=pass header.from={PF}\x01",
        f"dmarc=pass header.from={PF} é",
        # a stray token is not a result
        f"dmarc=pass header.from={PF} stray",
        # two dmarc results in one header is not ours
        f"dmarc=pass header.from={PF}; dmarc=pass header.from={PF}",
    ],
)
def test_unusual_trusted_headers_prove_nothing(results):
    raw = build(f"{AR} {AUTHSERV}; {results}")
    assert auth_of(raw) is Auth.NONE


def test_raw_bytes_outside_ascii_prove_nothing():
    raw = build(f"{AR} {AUTHSERV}; dmarc=pass header.from={PF} x=y").replace(b"x=y", "x=é".encode())
    assert auth_of(raw) is Auth.NONE


def test_a_duplicate_property_ignores_that_result():
    raw = build(f"{AR} {AUTHSERV}; dmarc=pass header.from={PF} header.from=evil.test")
    assert auth_of(raw) is Auth.NONE
    raw = build(f"{AR} {AUTHSERV}; dmarc=pass header.from=evil.test header.from={PF}")
    assert auth_of(raw) is Auth.NONE
    # another result in the same header still counts
    raw = build(
        f"{AR} {AUTHSERV}; dmarc=pass header.from={PF} header.from={PF}; dkim=pass header.d={PF}"
    )
    assert auth_of(raw) is Auth.PASS


def test_balanced_nested_comments_are_still_read():
    raw = build(f"{AR} {AUTHSERV} (a (nested) note); dmarc=pass (p=reject) header.from={PF}")
    assert auth_of(raw) is Auth.PASS


def test_a_folded_header_is_unfolded_by_hand():
    raw = build(f"{AR} {AUTHSERV};\n\tdkim=pass header.d={PF};\n dmarc=pass\n header.from={PF}")
    assert auth_of(raw) is Auth.PASS


def test_only_the_topmost_header_in_the_message_counts():
    # the topmost one is another server's: ours, lower down, is not trusted for a pass
    raw = build(f"{AR} mx.other.test; dmarc=none\n{DMARC_PASS}")
    assert auth_of(raw) is Auth.NONE


def test_trace_headers_do_not_change_which_header_counts():
    received = "Received: from mx.evil.test by relay.evil.test; Mon, 14 Dec 2026 10:00:00 +0000"
    # providers often write Received lines above their own header: still ours
    assert auth_of(build(f"{GOOD_FROM}\n{received}\n{DMARC_PASS}")) is Auth.PASS
    assert auth_of(build(f"{GOOD_FROM}\n{DMARC_PASS}\n{received}")) is Auth.PASS
    # a sender's own header below another server's topmost header never counts
    other = f"{AR} mx.other.test; dmarc=none"
    assert auth_of(build(f"{received}\n{other}\n{DMARC_PASS}")) is Auth.NONE


@pytest.mark.parametrize(
    ("from_addr", "dkim_d", "expected"),
    [
        (f"privacy@{PF}", PF, Auth.PASS),  # the From domain exactly
        (f"privacy@{PF}", "example.test", Auth.NONE),  # a parent that is not the broker
        ("no-reply@mail.records.example.test", "records.example.test", Auth.PASS),  # broker
        ("no-reply@mail.records.example.test", "mail.records.example.test", Auth.PASS),
        ("no-reply@mail.records.example.test", "example.test", Auth.NONE),
        ("no-reply@a.mail.records.example.test", "mail.records.example.test", Auth.NONE),
        (f"privacy@{PF}", "records.example.test", Auth.NONE),  # another broker's domain
    ],
)
def test_dkim_aligns_only_with_the_from_domain_or_the_broker_domain(
    brokers, from_addr, dkim_d, expected
):
    raw = build(
        f"From: {from_addr}\nAuthentication-Results: {AUTHSERV}; dkim=pass header.d={dkim_d}"
    )
    msg = msg_of(raw)
    address = sender_address(msg)
    broker = identify_broker(address, brokers)
    assert authenticate(msg, address, AUTHSERV, broker.domain) is expected


def _pf(brokers):
    return next(b for b in brokers if b.id == "peoplefinder-example")


def _plain(body: str):
    return msg_of(f"Content-Type: text/plain\r\n\r\n{body}\r\n".encode())


def _confirm_mail(body: str, ctype: str = "text/plain") -> bytes:
    head = f"{DMARC_PASS}\n{GOOD_FROM}\nContent-Type: {ctype}"
    return build(head, body)


async def test_a_restore_link_under_completion_wording_is_never_opened(brokers):
    body = (
        "Your listing has been removed.\r\nIf this was a mistake, click the link below to "
        f"restore your profile:\r\nhttps://{PF}/l/abc123"
    )
    client = FakeClient()
    raw = _confirm_mail(body)
    r = await agent(brokers, sending=True, fetcher=client).handle(
        "h", InboundMail(1, raw), sent_refs=SENT
    )
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION
    assert r.link_status is LinkStatus.NO_LINK and r.link_reason == "ambiguous mail"
    assert client.requested == []


def test_a_restore_link_is_never_chosen(brokers):
    body = (
        "We received your request.\r\nClick the link below to restore your listing:\r\n"
        f"https://{PF}/optout/confirm?t=1"
    )
    assert confirmation_link(_plain(body), _pf(brokers)) == (None, "ambiguous mail")


async def test_html_keep_your_profile_is_never_opened(brokers):
    html = (
        "<p>Please click the link to confirm your request.</p>"
        f'<a href="https://{PF}/optout/confirm?t=1">Click here to keep your profile</a>'
    )
    client = FakeClient()
    raw = _confirm_mail(html, "text/html")
    r = await agent(brokers, sending=True, fetcher=client).handle(
        "h", InboundMail(1, raw), sent_refs=SENT
    )
    assert r.link_status is LinkStatus.NO_LINK and r.link_reason == "ambiguous mail"
    assert client.requested == []


def test_a_reject_link_beside_the_confirm_link_leaves_both_alone(brokers):
    body = (
        f"Please click the link to confirm your request.\r\nConfirm: https://{PF}/verify/ok?t=1\r\n"
        f"Reject removal: https://{PF}/verify/reject?t=1"
    )
    assert confirmation_link(_plain(body), _pf(brokers)) == (None, "ambiguous mail")
    only_reject = f"Reject removal: https://{PF}/verify/reject?t=1"
    assert confirmation_link(_plain(only_reject), _pf(brokers))[0] is None


@pytest.mark.parametrize(
    "body",
    [
        f"Confirm here: https://{PF}/optout/confirm?go=deactivate",
        f"Deactivate: https://{PF}/l/x1",
        f"Click to reactivate: https://{PF}/activate?t=1",
        f"Didn't request this? Confirm: https://{PF}/confirm?t=1",
        f"Not you?\r\nhttps://{PF}/confirm?t=1",
        f"Withdraw your request\r\nhttps://{PF}/confirm?t=2",
        f"Confirm: https://{PF}/confirm/revoke?t=3",
        f"Confirm: https://{PF}/login/confirm?t=4",
        f"Confirm to stop: https://{PF}/confirm?t=5",
        f"Confirm: https://{PF}/sign%20in/confirm?t=6",
    ],
)
def test_bad_words_in_the_url_or_its_lines_drop_the_link(brokers, body):
    assert confirmation_link(_plain(body), _pf(brokers))[0] is None


@pytest.mark.parametrize(
    "body",
    [
        f"Here is your link: https://{PF}/l/abc",  # one neutral link, no confirm signal
        f"Click: https://{PF}/l/abc?step=reconfirm",  # not a whole word
        f"Please reconfirm\r\nhttps://{PF}/l/abc",  # the line before is not its own line
        f"Confirm below.\r\n\r\nhttps://{PF}/l/abc",
    ],
)
def test_a_link_needs_a_confirm_signal_of_its_own(brokers, body):
    assert confirmation_link(_plain(body), _pf(brokers)) == (None, "no confirm signal")


@pytest.mark.parametrize(
    "body",
    [
        f"Confirm: https://{PF}/l/abc",  # its own line
        f"Click here: https://{PF}/optout/verify?t=1",  # its path
        f"Click here: https://{PF}/l?step=validate",  # its query
        f"Activate your opt-out: https://{PF}/l/abc",
    ],
)
def test_a_confirm_signal_on_the_link_itself_is_enough(brokers, body):
    assert confirmation_link(_plain(body), _pf(brokers))[0] == body.rsplit(" ", 1)[1]


@pytest.mark.parametrize(
    "html",
    [
        # the bad words after the anchor, in its short parent block
        f'<p>Click <a href="https://{PF}/optout/confirm?t=1">here</a> to keep your profile.</p>',
        # the text just before the anchor
        f'<p>To restore your listing:</p><p><a href="https://{PF}/l/x">Confirm</a></p>',
    ],
)
def test_html_words_around_an_anchor_drop_it(brokers, html):
    assert confirmation_link(_links_mail(html), _pf(brokers))[0] is None


# --- UIDs whose fetch keeps failing ------------------------------------------------------


class StuckMailbox(ScriptedMailbox):
    """A mailbox where some UIDs exist but never come back from a FETCH."""

    def __init__(self, messages, broken):
        super().__init__(messages)
        self.broken = set(broken)

    async def fetch_new(self, since_uid):
        mails = []
        for uid in sorted(u for u in self.messages if u > since_uid)[:200]:
            if uid in self.broken:
                return FetchBatch(mails, failed=uid, uidvalidity=self.uidvalidity)
            mails.append(InboundMail(uid, self.messages[uid]))
        return FetchBatch(mails, uidvalidity=self.uidvalidity)

    async def fetch_uids(self, uids):
        self.recheck_calls.append(list(uids))
        mails = [
            InboundMail(u, self.messages[u])
            for u in uids
            if u in self.messages and u not in self.broken
        ]
        missing = {u for u in uids if u not in self.messages}
        broken = sorted(u for u in uids if u in self.broken)
        return FetchBatch(
            mails, missing=missing, failed=broken[0] if broken else None, uidvalidity=7
        )


async def test_a_uid_that_never_fetches_is_skipped_after_three_runs(brokers, tmp_path):
    from dbr.agents.inbox import FETCH_FAILURES_BEFORE_SKIP

    assert FETCH_FAILURES_BEFORE_SKIP == 3
    rejected = (MAIL / "04-rejected.eml").read_bytes()
    box = StuckMailbox({1: rejected, 2: rejected, 3: rejected}, broken={2})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    path = tmp_path / "inbox" / "h.json"
    for n in (1, 2):
        run = await run_inbox("h", box, agent(brokers), evidence, state)
        assert run.stopped_at == 2 and json.loads(path.read_text())["last_uid"] == 1
        assert json.loads(path.read_text())["fetch_failures"] == {"2": n}
    third = await run_inbox("h", box, agent(brokers), evidence, state)
    assert third.skipped == [2]
    saved = json.loads(path.read_text())
    assert saved["last_uid"] == 2 and saved["pending"] == {"2": 0}
    assert saved["fetch_failures"] == {}
    (line,) = [x for x in evidence.read() if x["step"] == "inbox_skipped"]
    assert set(line) == {"at", "household_id", "step", "uid", "failures"}
    assert line["uid"] == 2 and line["failures"] == 3
    # the mail after it is read on the next run; the skipped one is rechecked
    fourth = await run_inbox("h", box, agent(brokers), evidence, state)
    assert [r.kind for r in fourth.results] == [ReplyKind.REJECTED]
    assert json.loads(path.read_text())["last_uid"] == 3
    assert [2] in box.recheck_calls


async def test_a_fetch_that_works_again_clears_its_failure_count(brokers, tmp_path):
    rejected = (MAIL / "04-rejected.eml").read_bytes()
    box = StuckMailbox({1: rejected, 2: rejected}, broken={2})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    box.broken = set()
    run = await run_inbox("h", box, agent(brokers), evidence, state)
    assert len(run.results) == 1 and run.skipped == []
    saved = json.loads((tmp_path / "inbox" / "h.json").read_text())
    assert saved["fetch_failures"] == {} and saved["last_uid"] == 2


async def test_a_failed_recheck_fetch_counts_as_a_try(brokers, tmp_path):
    from dbr.agents.inbox import MAX_RECHECKS

    box = StuckMailbox({1: unknown_mail(1)}, broken=set())
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box, agent(brokers), evidence, state)
    path = tmp_path / "inbox" / "h.json"
    assert json.loads(path.read_text())["pending"] == {"1": 0}
    box.broken = {1}  # still there, but never comes back
    for n in range(1, MAX_RECHECKS):
        await run_inbox("h", box, agent(brokers), evidence, state)
        assert json.loads(path.read_text())["pending"] == {"1": n}
    await run_inbox("h", box, agent(brokers), evidence, state)
    assert json.loads(path.read_text())["pending"] == {}
    (line,) = [x for x in evidence.read() if x["step"] == "inbox_dropped"]
    assert line["uid"] == 1 and line["reason"] == "recheck fetch failed too often"
    calls = len(box.recheck_calls)
    await run_inbox("h", box, agent(brokers), evidence, state)
    assert len(box.recheck_calls) == calls  # not asked for again


# --- third review: one whole-mail rule for confirmation links ---------------------------

LINK = f"https://{PF}/optout/confirm?token=fict-0002&id=7"
ASK = "Please click the link below to confirm your opt-out request."


def mime(plain: str | None, html: str | None = None, *, subject: str | None = None) -> bytes:
    """An authenticated broker mail with a text/plain part, a text/html part, or both
    (multipart/alternative), UTF-8, 8bit, CRLF line endings."""
    subject = subject or f"Re: Personal information deletion request [ref {REF}]"
    head = [
        DMARC_PASS,
        GOOD_FROM,
        f"Subject: {subject}",
        "Message-ID: <m-1@peoplefinder.example.test>",
    ]
    parts = [
        (ctype, text)
        for ctype, text in (("text/plain", plain), ("text/html", html))
        if text is not None
    ]

    def part(ctype: str, text: str) -> list[str]:
        return [
            f'Content-Type: {ctype}; charset="utf-8"',
            "Content-Transfer-Encoding: 8bit",
            "",
            *text.split("\n"),
        ]

    if len(parts) == 1:
        lines = head + part(*parts[0])
    else:
        lines = [
            *head,
            "MIME-Version: 1.0",
            'Content-Type: multipart/alternative; boundary="b"',
            "",
        ]
        for ctype, text in parts:
            lines += ["--b", *part(ctype, text)]
        lines.append("--b--")
    return "\r\n".join(lines).encode("utf-8") + b"\r\n"


async def open_with_refs(brokers, raw: bytes, refs=SENT):
    client = FakeClient()
    r = await agent(brokers, sending=True, fetcher=client).handle(
        "h", InboundMail(1, raw), sent_refs=refs
    )
    return r, client


async def test_a_clean_plain_confirmation_is_opened(brokers):
    r, client = await open_with_refs(brokers, mime(f"Hello,\n\n{ASK}\n\nConfirm: {LINK}\n"))
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION
    assert r.link_status is LinkStatus.OPENED and client.requested == [(LINK, PF)]


async def test_the_same_link_in_both_parts_in_another_query_order_is_one_link(brokers):
    swapped = f"https://{PF}/optout/confirm?id=7&token=fict-0002#top"
    html = f"<p>{ASK}</p><p><a href='{swapped}'>Confirm my opt-out</a></p>"
    r, client = await open_with_refs(brokers, mime(f"{ASK}\n{LINK}\n", html))
    assert r.link_status is LinkStatus.OPENED and len(client.requested) == 1
    assert client.requested[0][0] in (LINK, swapped)


@pytest.mark.parametrize(
    ("refs", "subject"),
    [
        (SENT, "Re: Personal information deletion request"),  # no ref at all
        (SENT, "Re: Personal information deletion request [ref 0123456789]"),  # not ours
        (frozenset(), None),  # nothing was ever sent
        (frozenset({("records-example", REF)}), None),  # sent, but to another broker
    ],
)
async def test_a_link_needs_a_ref_this_household_sent(brokers, refs, subject):
    raw = mime(f"{ASK}\nConfirm: {LINK}\n", subject=subject)
    r, client = await open_with_refs(brokers, raw, refs)
    assert r.link_status is LinkStatus.NO_LINK and r.link_reason == "no matching request"
    assert client.requested == []


def test_sent_refs_come_from_sent_outbox_lines_of_this_household(tmp_path):
    evidence = EvidenceLog(tmp_path, "h")
    record_sent(evidence, "aaaaaaaaaa")
    record_sent(evidence, "bbbbbbbbbb", broker_id="records-example")
    evidence.write("outbox", broker_id="peoplefinder-example", listing_key="c" * 16, status="held")
    evidence.write("inbox", broker_id="peoplefinder-example", ref="dddddddddd", kind="x")
    other = EvidenceLog(tmp_path, "h")
    other.household_id = "someone-else"
    record_sent(other, "eeeeeeeeee")
    assert read_sent_refs(evidence) == {
        ("peoplefinder-example", "aaaaaaaaaa"),
        ("records-example", "bbbbbbbbbb"),
    }
    assert read_sent_refs(EvidenceLog(tmp_path, "nobody")) == frozenset()


async def test_run_inbox_reads_the_sent_refs_from_the_evidence_log(brokers, tmp_path):
    box = ScriptedMailbox({1: (MAIL / "01-needs-confirmation.eml").read_bytes()})
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    (r,) = (await run_inbox("h", box, agent(brokers), evidence, state)).results
    assert r.link_status is LinkStatus.NO_LINK and r.link_reason == "no matching request"
    box.messages = {2: (MAIL / "01-needs-confirmation.eml").read_bytes()}
    record_sent(evidence)
    (r,) = (await run_inbox("h", box, agent(brokers), evidence, state)).results
    assert r.link_status is LinkStatus.HELD


# Each of these bypassed the old "words near the link" filter. Each must leave the link
# alone (no_link) and request nothing.
REPROS = {
    "split by tags": (
        ASK,
        f"<p>{ASK}</p><p>To re<b>sto</b>re your listing use the link.</p>"
        f"<a href='{LINK}'>Confirm</a>",
        "ambiguous mail",
    ),
    "zero-width space": (f"{ASK}\nTo re​store your listing: {LINK}", None, "ambiguous mail"),
    "soft hyphen": (f"{ASK}\nTo un­do it: {LINK}", None, "ambiguous mail"),
    "word joiner": (f"{ASK}\nKe⁠ep my profile, confirm: {LINK}", None, "ambiguous mail"),
    "cyrillic lookalike": (f"{ASK}\nTo rеstore your listing: {LINK}", None, "unusual text"),
    "fullwidth letters": (f"{ASK}\nｒｅｓｔｏｒｅ: {LINK}", None, "ambiguous mail"),
    "re-activate": (f"{ASK}\nClick to re-activate your listing: {LINK}", None, "ambiguous mail"),
    "reinstate": (f"{ASK}\nConfirm to reinstate your listing: {LINK}", None, "ambiguous mail"),
    "relist": (f"{ASK}\nConfirm to relist your profile: {LINK}", None, "ambiguous mail"),
    "republish": (f"{ASK}\nConfirm to republish your page: {LINK}", None, "ambiguous mail"),
    "re-enable": (f"{ASK}\nConfirm to re-enable your page: {LINK}", None, "ambiguous mail"),
    "unhide": (f"{ASK}\nConfirm to unhide your page: {LINK}", None, "ambiguous mail"),
    "revert": (f"{ASK}\nConfirm to revert this change: {LINK}", None, "ambiguous mail"),
    "opt back in": (f"{ASK}\nConfirm to opt back in: {LINK}", None, "ambiguous mail"),
    "put it back": (
        f"{ASK}\nChanged your mind? We can put it back online: {LINK}",
        None,
        "ambiguous mail",
    ),
    "html comment shifts the window": (
        ASK,
        f"<p>{ASK}</p><p>Want to restore your listing?<!-- {'x' * 400} --></p>"
        f"<p>{'filler text ' * 40}</p><p><a href='{LINK}'>Confirm</a></p>",
        "ambiguous mail",
    ),
    "text far above the link": (
        f"{ASK}\nTo restore your profile instead,\n\nplease note\n\nthat\n\nConfirm: {LINK}",
        None,
        "ambiguous mail",
    ),
    "text far below the link": (
        f"{ASK}\nConfirm: {LINK}\n\n\n\n\n{'Thanks. ' * 50}\nThe link above restores it.",
        None,
        "ambiguous mail",
    ),
    "plain and html disagree": (
        f"{ASK}\nConfirm: {LINK}",
        f"<p>Click to restore your listing:</p><a href='{LINK}'>here</a>",
        "ambiguous mail",
    ),
    "html part has another link": (
        f"{ASK}\nConfirm: {LINK}",
        f"<p>{ASK}</p><a href='https://{PF}/l/other'>Confirm</a>",
        "ambiguous links",
    ),
    "html part has no link": (f"{ASK}\nConfirm: {LINK}", f"<p>{ASK}</p>", "ambiguous links"),
    "query-order variant beside bad words": (
        f"{ASK}\nConfirm: https://{PF}/c?a=1&b=2",
        f"<p>Restore your listing:</p><a href='https://{PF}/c?b=2&a=1'>here</a>",
        "ambiguous mail",
    ),
    "two links differing only in a value": (
        f"{ASK}\nConfirm: https://{PF}/c?a=1&b=2\nConfirm: https://{PF}/c?b=3&a=1",
        None,
        "ambiguous links",
    ),
    "bad word only in the url": (
        f"{ASK}\nConfirm: https://{PF}/c/%2575ndo",
        None,
        "ambiguous mail",
    ),
    "completion wording only in html": (
        f"{ASK}\nConfirm: {LINK}",
        f"<p>Your listing has been removed.</p><a href='{LINK}'>Confirm</a>",
        "ambiguous mail",
    ),
    "account in the subject": (f"{ASK}\nConfirm: {LINK}", None, "ambiguous mail"),
}


@pytest.mark.parametrize("case", sorted(REPROS))
async def test_reviewer_repros_never_open_a_link(brokers, case):
    plain, html, reason = REPROS[case]
    subject = (
        f"Re: Personal information deletion request - your account [ref {REF}]"
        if case == "account in the subject"
        else None
    )
    r, client = await open_with_refs(brokers, mime(plain, html, subject=subject))
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION, case
    assert (r.link_status, r.link_reason) == (LinkStatus.NO_LINK, reason), case
    assert client.requested == []


@pytest.mark.parametrize(
    "attrs",
    [
        "hidden",
        'aria-hidden="true"',
        'style="display: none"',
        'style="visibility:hidden"',
        'style="font-size:0px"',
        'style="opacity: 0"',
        'style="max-height:0;overflow:hidden"',
        'style="width:0;height:0"',
    ],
)
async def test_a_hidden_link_on_the_broker_domain_leaves_the_mail_alone(brokers, attrs):
    html = f"<p>{ASK}</p><div {attrs}><a href='https://{PF}/l/hid'>x</a></div>"
    html += f"<a href='{LINK}'>Confirm</a>"
    r, client = await open_with_refs(brokers, mime(f"{ASK}\nConfirm: {LINK}", html))
    assert (r.link_status, r.link_reason) == (LinkStatus.NO_LINK, "hidden link")
    assert client.requested == []


async def test_hidden_text_is_no_confirm_signal(brokers):
    html = (
        f"<p>{ASK}</p><a href='https://{PF}/l/abc'>Click here"
        "<span style='display:none'>confirm</span></a>"
    )
    r, client = await open_with_refs(brokers, mime(None, html))
    assert (r.link_status, r.link_reason) == (LinkStatus.NO_LINK, "no confirm signal")
    assert client.requested == []


async def test_visible_styles_that_are_not_zero_still_count(brokers):
    html = (
        f"<p style='font-size:0.9em;opacity:0.8;line-height:0'>{ASK}</p>"
        f"<a style='width:100px' href='{LINK}'>Confirm</a>"
    )
    r, client = await open_with_refs(brokers, mime(None, html))
    assert r.link_status is LinkStatus.OPENED and client.requested == [(LINK, PF)]


def test_rejection_wording_in_the_html_part_is_classified():
    from dbr.agents.inbox import parse, visible_text

    msg = parse(mime(ASK, "<p>We could not find your record.</p>"))
    assert classify_rules("Re: x", visible_text(msg)) is ReplyKind.REJECTED


# The reviewer's header repro: a bare CR makes the parser see a forged header on top.
FORGED_TOP = f"Received: from helo\rAuthentication-Results: {AUTHSERV}; dmarc=pass header.from={PF}"


def test_a_bare_cr_in_the_header_block_proves_nothing():
    real = f"Authentication-Results: {AUTHSERV}; dmarc=none header.from={PF}"
    raw = build(f"{FORGED_TOP}\n{real}\n{GOOD_FROM}")
    msg = msg_of(raw)
    assert authenticate(msg, sender_address(msg) or "", AUTHSERV) is Auth.PASS  # the bug
    assert auth_of(raw) is Auth.NONE


@pytest.mark.parametrize(
    "raw",
    [
        # CRLF headers with one bare LF line
        f"{DMARC_PASS}\r\n{GOOD_FROM}\nSubject: x [ref {REF}]\r\n\r\nbody\r\n".encode(),
        # LF headers with one CRLF line
        f"{DMARC_PASS}\n{GOOD_FROM}\r\nSubject: x [ref {REF}]\n\nbody\n".encode(),
        # bare CR line endings only
        f"{DMARC_PASS}\r{GOOD_FROM}\rSubject: x\r\rbody\r".encode(),
    ],
)
def test_mixed_line_endings_in_the_header_block_prove_nothing(raw):
    assert auth_of(raw) is Auth.NONE


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_one_kind_of_line_ending_is_fine(eol):
    raw = f"{DMARC_PASS}{eol}{GOOD_FROM}{eol}Subject: x{eol}{eol}a\rb{eol}".encode()
    assert auth_of(raw) is Auth.PASS  # a bare CR in the body is not the header block


async def test_the_header_repro_never_opens_a_link(brokers):
    real = f"Authentication-Results: {AUTHSERV}; dmarc=none header.from={PF}"
    raw = build(f"{FORGED_TOP}\n{real}\n{GOOD_FROM}", f"{ASK}\r\nConfirm: {LINK}")
    r, client = await open_with_refs(brokers, raw)
    assert r.link_status is LinkStatus.SKIPPED and r.link_reason == "sender not authenticated"
    assert client.requested == []


@pytest.mark.parametrize(
    "from_line",
    [
        f"From: Privacy <=?utf-8?q?privacy?=@{PF}>",
        f"From: =?utf-8?q?privacy?=@{PF}",
        "From: privacy@=?utf-8?q?peoplefinder?=.example.test",
    ],
)
def test_an_encoded_word_in_the_from_address_is_suspicious(from_line):
    assert sender_address(msg_of(build(from_line))) is None


def test_an_encoded_word_in_the_display_name_is_fine():
    raw = build(f"From: =?utf-8?q?Privacy_Team?= <privacy@{PF}>")
    assert sender_address(msg_of(raw)) == f"privacy@{PF}"


# --- Gmail as the mailbox --------------------------------------------------------------

GMAIL = "mx.google.com"
# The shape Gmail gives a received mail: its own ARC set first, then its
# Authentication-Results, multi-line and with comments. Values are fictional.
GMAIL_HEADERS = f"""Delivered-To: removals@example.test
ARC-Seal: i=1; a=rsa-sha256; t=1765800000; cv=none; d=google.com; s=arc-20240605; b=fict
ARC-Authentication-Results: i=1; {GMAIL};
       dkim=pass header.i=@{PF} header.s=s1 header.b=fict;
       spf=pass (google.com: domain of privacy@{PF} designates 192.0.2.10 as permitted sender) smtp.mailfrom=privacy@{PF};
       dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from={PF}
Return-Path: <privacy@{PF}>
Received-SPF: pass (google.com: domain of privacy@{PF} designates 192.0.2.10 as permitted sender) client-ip=192.0.2.10;
Authentication-Results: {GMAIL};
       dkim=pass header.i=@{PF} header.s=s1 header.b=fict;
       spf=pass (google.com: domain of privacy@{PF} designates 192.0.2.10 as permitted sender) smtp.mailfrom=privacy@{PF};
       dmarc={{dmarc}} (p=REJECT sp=REJECT dis=NONE) header.from={PF}
{GOOD_FROM}"""  # noqa: E501 - real Gmail header lines are this long


def test_gmail_authentication_results_are_read():
    assert auth_of(build(GMAIL_HEADERS.format(dmarc="pass")), authserv=GMAIL) is Auth.PASS
    assert auth_of(build(GMAIL_HEADERS.format(dmarc="fail")), authserv=GMAIL) is Auth.FAIL


def test_a_sender_forged_gmail_header_below_gmails_own_proves_nothing():
    forged = f"Authentication-Results: {GMAIL}; dmarc=pass header.from={PF}"
    raw = build(GMAIL_HEADERS.format(dmarc="none") + "\n" + forged)
    assert auth_of(raw, authserv=GMAIL) is Auth.NONE
