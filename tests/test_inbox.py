"""Inbox agent: broker replies from the alias mailbox, read offline from .eml fixtures."""

import email
import email.policy
import hashlib
import json
import shutil
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from agent_framework import Agent, BaseChatClient, ChatResponse, Message

from dbr.agents.inbox import (
    INBOX_INSTRUCTIONS,
    MAX_PENDING,
    TEXT_CAP,
    Auth,
    InboxAgent,
    InboxState,
    LinkOpener,
    auth_domain,
    authenticate,
    classify_detail,
    classify_rules,
    confirmation_link,
    identify_broker,
    message_key,
    parse_ref,
    read_sent_refs,
    run_inbox,
    sender_address,
    visible_text,
)
from dbr.catalog import load_catalog
from dbr.evidence import EvidenceLog
from dbr.ledger import Ledger, LedgerError, ThreadState
from dbr.locks import LockHeld
from dbr.mail.imap import MAX_PER_RUN, DirectoryMailbox, FetchBatch, InboundMail
from dbr.models import (
    Channel,
    LegalBasis,
    LetterKind,
    LinkStatus,
    RemovalAction,
    ReplyDetail,
    ReplyKind,
)

from .conftest import FIXTURES, NAMES


class CannedClient(BaseChatClient):
    """A chat client that answers with one canned reply (or fails): no network."""

    def __init__(self, reply: str, fail: bool = False) -> None:
        super().__init__()
        self.reply, self.fail, self.prompts = reply, fail, []

    async def _inner_get_response(self, *, messages, stream, options, **kwargs):
        self.prompts.append(messages[-1].text)
        if self.fail:
            raise RuntimeError("model down")
        return ChatResponse(messages=[Message(role="assistant", contents=[self.reply])])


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
        assert set(line) - {"detail"} == {
            "at",
            "household_id",
            "step",
            "broker_id",
            "message_key",
            "ref",
            "kind",
            "link_status",
            "verified",
            "decided_by",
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


@pytest.mark.parametrize(
    ("from_addr", "props", "expected"),
    [
        # Gmail's form: the signer as header.i, no header.d
        (f"privacy@{PF}", f"header.i=@{PF} header.s=s1", Auth.PASS),
        (f"privacy@{PF}", f"header.i=privacy@{PF}", Auth.PASS),
        (f"privacy@{PF}", f"header.i=bounce@mail.{PF}", Auth.NONE),  # below From: not equal
        (f"privacy@mail.{PF}", f"header.i=@mail.{PF}", Auth.PASS),
        (f"privacy@{PF}", f"header.i=@x.mail.{PF}", Auth.NONE),
        (f"privacy@{PF}", "header.i=@example.test", Auth.NONE),  # a parent, not the broker
        (f"privacy@{PF}", "header.i=@evil.test", Auth.NONE),
        (f"privacy@{PF}", f"header.i=@{PF}.evil.test", Auth.NONE),
        (f"privacy@{PF}", f"header.i=@evil{PF}", Auth.NONE),
        (f"privacy@{PF}", "header.i=@test", Auth.NONE),
        (f"privacy@{PF}", f"header.i={PF}", Auth.NONE),  # no @: not an identity
        (f"privacy@{PF}", f"header.i=x@evil.test@{PF}", Auth.PASS),  # after the last @
        (f"privacy@{PF}", f"header.i=@{PF}@evil.test", Auth.NONE),
        (f"privacy@{PF}", "header.i=@records.example.test", Auth.NONE),  # another broker
        ("no-reply@mail.records.example.test", "header.i=@records.example.test", Auth.PASS),
        ("no-reply@mail.records.example.test", "header.i=@example.test", Auth.NONE),
        # a header.d given decides alone, whatever header.i says
        (f"privacy@{PF}", f"header.d=evil.test header.i=@{PF}", Auth.NONE),
        (f"privacy@{PF}", f"header.d={PF} header.i=@evil.test", Auth.PASS),
        # the existing anti-forgery parsing still holds
        (f"privacy@{PF}", f'header.i="@{PF}"', Auth.NONE),
        (f"privacy@{PF}", f"header.i=@evil.test header.i=@{PF}", Auth.NONE),
        (f"privacy@{PF}", f"(header.i=@{PF})", Auth.NONE),
    ],
)
def test_dkim_header_i_aligns_like_header_d(brokers, from_addr, props, expected):
    raw = build(f"From: {from_addr}\nAuthentication-Results: {AUTHSERV}; dkim=pass {props}")
    msg = msg_of(raw)
    address = sender_address(msg)
    broker = identify_broker(address, brokers)
    assert authenticate(msg, address, AUTHSERV, auth_domain(address, broker)) is expected


def test_gmail_dkim_alone_authenticates():
    """Gmail writes dkim=pass header.i=@domain with no header.d: with no dmarc result it
    still proves the From domain."""
    headers = f"""Authentication-Results: {GMAIL};
       dkim=pass header.i=@{PF} header.s=s1 header.b=fict;
       spf=pass smtp.mailfrom={PF}
{GOOD_FROM}"""
    assert auth_of(build(headers), authserv=GMAIL) is Auth.PASS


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
    assert r.link_status is LinkStatus.NO_LINK
    # A mail with no ref and no recent open request to that broker is not tied either.
    no_ref = subject is not None and "[ref" not in subject
    assert r.link_reason == ("no ref and no recent request" if no_ref else "no matching request")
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
    # Gmail's own header proves nothing here: no dmarc pass and no dkim pass (its
    # header.i=@domain would now count as one).
    own = GMAIL_HEADERS.format(dmarc="none").replace("dkim=pass", "dkim=none")
    raw = build(own + "\n" + forged)
    assert auth_of(raw, authserv=GMAIL) is Auth.NONE


# --- what a broker asks for (detail) -----------------------------------------------------


def detail_of(subject: str, text: str) -> ReplyDetail | None:
    return classify_detail(subject, text, classify_rules(subject, text))


@pytest.mark.parametrize(
    ("text", "kind", "detail"),
    [
        ("Please send a copy of your ID.", ReplyKind.NEEDS_INFO, ReplyDetail.ID),
        (
            "Send a photo ID, or use our online form. Date of birth too.",
            ReplyKind.NEEDS_INFO,
            ReplyDetail.ID,
        ),
        (
            "Send your date of birth, and submit your request through our web form.",
            ReplyKind.NEEDS_INFO,
            ReplyDetail.FORM,
        ),
        ("We need your date of birth.", ReplyKind.NEEDS_INFO, ReplyDetail.DETAILS),
        ("Please use our online form to opt out.", ReplyKind.NEEDS_INFO, ReplyDetail.FORM),
        ("We could not find a record for you.", ReplyKind.REJECTED, ReplyDetail.NO_RECORD),
        ("We are unable to remove this listing.", ReplyKind.REJECTED, ReplyDetail.REFUSED),
        ("You are not eligible.", ReplyKind.REJECTED, ReplyDetail.REFUSED),
        (
            "No record found; we cannot remove what we do not hold.",
            ReplyKind.REJECTED,
            None,
        ),
        (
            "Your listing has been removed. No record remains.",
            ReplyKind.REJECTED,
            ReplyDetail.NO_RECORD,
        ),
        ("Thanks for writing.", ReplyKind.UNKNOWN, None),
        ("Your listing has been removed.", ReplyKind.CONFIRMED, None),
    ],
)
def test_detail_by_rules(text, kind, detail):
    assert classify_rules("Re: request", text) is kind
    assert detail_of("Re: request", text) is detail


def test_a_form_phrase_beside_completion_is_not_a_form_request():
    text = "Your data has been removed. You may use our online form for anything else."
    assert classify_rules("Re: x", text) is ReplyKind.CONFIRMED
    assert detail_of("Re: x", text) is None
    # a clear ask beside a clear completion: neither closed nor answered
    both = "We need your date of birth. Your data has been removed. Use our online form."
    assert classify_rules("Re: x", both) is ReplyKind.UNKNOWN
    assert classify_detail("Re: x", both, ReplyKind.NEEDS_INFO) is None


def test_a_quoted_copy_of_our_letter_gives_no_detail():
    text = "Thanks.\n> Please send a copy of your ID\n> we could not find you"
    assert detail_of("Re: x", text) is None


async def test_the_model_never_gives_a_detail(brokers):
    model = Agent(
        client=CannedClient('{"kind": "needs_info"}'), instructions=INBOX_INSTRUCTIONS, name="i"
    )
    r = await agent(brokers, model=model).handle("h", mail("08-injection.eml"))
    assert r.kind is ReplyKind.NEEDS_INFO and r.decided_by == "model" and r.detail is None


async def test_handle_sets_detail_and_verified(brokers):
    r = await agent(brokers).handle("h", mail("03-needs-info.eml"))
    assert r.verified is True and r.detail is not None
    r = await agent(brokers).handle("h", mail("04-rejected.eml"))
    assert r.verified is True and r.detail in (ReplyDetail.NO_RECORD, ReplyDetail.REFUSED)
    r = await agent(brokers, authserv=None).handle("h", mail("03-needs-info.eml"))
    assert r.verified is False
    r = await agent(brokers).handle("h", mail("07-spoofed.eml"))
    assert r.kind is ReplyKind.SUSPICIOUS and r.verified is False


# --- a broker that writes from another mail domain ---------------------------------------

MD = "privacy-desk.test"


@pytest.fixture
def desk_brokers(brokers):
    return [
        b.model_copy(update={"mail_domain": MD}) if b.id == "peoplefinder-example" else b
        for b in brokers
    ]


def desk_mail(
    *,
    auth: str | None = f"Authentication-Results: {AUTHSERV}; dmarc=pass header.from={MD}",
    sender=f"help@{MD}",
    body="Please send a copy of your ID.",
) -> bytes:
    head = [f"From: Desk <{sender}>"] + ([auth] if auth else [])
    head += [f"Subject: Re: request [ref {REF}]", "Message-ID: <d-1@privacy-desk.test>"]
    return ("\r\n".join(head) + "\r\n\r\n" + body + "\r\n").encode()


def test_identify_by_mail_domain_and_its_subdomains(desk_brokers):
    for addr in (f"a@{MD}", f"a@x.{MD}"):
        b = identify_broker(addr, desk_brokers)
        assert b is not None and b.id == "peoplefinder-example"
    assert identify_broker(f"a@evil{MD}", desk_brokers) is None
    assert identify_broker(f"a@{MD}.evil.test", desk_brokers) is None


def test_the_domain_match_wins_over_a_mail_domain(brokers):
    other = [
        b.model_copy(update={"mail_domain": "records.example.test"})
        if b.id == "peoplefinder-example"
        else b
        for b in brokers
    ]
    assert identify_broker("a@records.example.test", other).id == "records-example"


def test_a_mail_host_shared_by_two_brokers_names_nobody(brokers):
    shared = [b.model_copy(update={"mail_domain": MD}) for b in brokers[:2]]
    assert identify_broker(f"a@{MD}", shared) is None


async def test_a_mail_from_the_mail_domain_is_identified_and_authenticated(desk_brokers):
    r = await agent(desk_brokers).handle("h", InboundMail(1, desk_mail()))
    assert r.broker_id == "peoplefinder-example" and r.ref == REF
    assert r.kind is ReplyKind.NEEDS_INFO and r.verified is True and r.detail is ReplyDetail.ID


@pytest.mark.parametrize(
    "auth",
    [
        None,
        f"Authentication-Results: {AUTHSERV}; dmarc=pass header.from={PF}",  # the other domain
        f"Authentication-Results: {AUTHSERV}; dkim=pass header.d={PF}",  # broker domain, not From
        f"Authentication-Results: {AUTHSERV}; spf=pass smtp.mailfrom={MD}",
    ],
)
async def test_a_mail_domain_mail_needs_proof_for_the_mail_domain(desk_brokers, auth):
    r = await agent(desk_brokers).handle("h", InboundMail(1, desk_mail(auth=auth)))
    assert r.broker_id == "peoplefinder-example" and r.verified is False


async def test_dkim_for_the_mail_domain_covers_its_subdomains(desk_brokers):
    auth = f"Authentication-Results: {AUTHSERV}; dkim=pass header.d={MD}"
    raw = desk_mail(auth=auth, sender=f"help@sub.{MD}")
    r = await agent(desk_brokers).handle("h", InboundMail(1, raw))
    assert r.broker_id == "peoplefinder-example" and r.verified is True
    wrong = f"Authentication-Results: {AUTHSERV}; dkim=pass header.d={PF}"
    r = await agent(desk_brokers).handle(
        "h", InboundMail(1, desk_mail(auth=wrong, sender=f"help@sub.{MD}"))
    )
    assert r.verified is False


async def test_a_forged_mail_domain_mail_is_suspicious(desk_brokers):
    auth = f"Authentication-Results: {AUTHSERV}; dmarc=fail header.from={MD}"
    r = await agent(desk_brokers).handle("h", InboundMail(1, desk_mail(auth=auth)))
    assert r.kind is ReplyKind.SUSPICIOUS and r.verified is False


async def test_a_link_outside_the_broker_domain_is_not_opened_from_the_mail_domain(desk_brokers):
    link = f"https://{MD}/optout/confirm?token=fict-0002"
    body = f"Please click the link to confirm your request:\n{link}\n"
    client = FakeClient()
    r = await agent(desk_brokers, sending=True, fetcher=client).handle(
        "h", InboundMail(1, desk_mail(body=body)), sent_refs=SENT
    )
    assert r.kind is ReplyKind.NEEDS_CONFIRMATION and r.verified is True
    assert r.link_status is LinkStatus.NO_LINK and client.requested == []
    # a link on the broker's own domain, in a mail from the mail domain, is still fine
    ok = f"Please click the link to confirm your request:\n{CONFIRM_LINK}\n"
    r = await agent(desk_brokers, sending=True, fetcher=client).handle(
        "h", InboundMail(1, desk_mail(body=ok)), sent_refs=SENT
    )
    assert r.link_status is LinkStatus.OPENED and client.requested[0][0] == CONFIRM_LINK


# --- the evidence's sent refs ---------------------------------------------------------------


def test_follow_up_letters_are_not_a_source_of_refs(tmp_path):
    evidence = EvidenceLog(tmp_path, "h")
    for letter, ref in (("reminder", "1111111111"), ("direct", "2222222222"), (None, "3333333333")):
        extra = {} if letter is None else {"letter": letter}
        evidence.write("outbox", broker_id="b", listing_key=ref + "000000", status="sent", **extra)
    assert read_sent_refs(evidence) == {("b", "2222222222"), ("b", "3333333333")}


# --- the ledger ---------------------------------------------------------------------------

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
LKEY = REF + "000000"
OPEN = "peoplefinder-example"


def sent_ledger(tmp_path, *, hid="h") -> Ledger:
    led = Ledger(tmp_path, hid)
    led.queue(LetterKind.DIRECT, "p1", OPEN, LKEY, None, NOW)
    action = RemovalAction(
        household_id=hid,
        person_id="p1",
        broker_id=OPEN,
        listing_key=LKEY,
        channel=Channel.EMAIL,
        legal_basis=LegalBasis.VOLUNTARY,
        to="privacy@peoplefinder.example.test",
        subject="s",
        body="b",
    )
    res = led.reserve(action, NOW)
    led.finish(res, "sent", NOW)
    return led


def thread_of(led: Ledger):
    return led.thread(LKEY)


def box_of(messages: dict[int, bytes]) -> ScriptedMailbox:
    return ScriptedMailbox(messages)


def reply_mail(body: str, *, auth=True, msg_id="r-1") -> bytes:
    head = [GOOD_FROM]
    if auth:
        head.append(DMARC_PASS)
    head += [f"Subject: Re: request [ref {REF}]", f"Message-ID: <{msg_id}@{PF}>"]
    return ("\r\n".join(head) + "\r\n\r\n" + body + "\r\n").encode()


async def run_with(brokers, tmp_path, led, messages, **kw):
    return await run_inbox(
        "h",
        box_of(messages),
        agent(brokers),
        EvidenceLog(tmp_path, "h"),
        InboxState(tmp_path, "h"),
        led,
        **kw,
    )


async def test_without_a_ledger_nothing_changes(brokers, tmp_path):
    run = await run_with(brokers, tmp_path, None, {1: reply_mail("Please send a copy of your ID.")})
    assert run.results[0].detail is ReplyDetail.ID and not run.ledger_failed


async def test_a_verified_ask_reaches_the_ledger_and_the_run_marks_the_inbox_read(
    brokers, tmp_path
):
    led = sent_ledger(tmp_path)
    run = await run_with(brokers, tmp_path, led, {1: reply_mail("Please send a copy of your ID.")})
    assert run.complete and led.inbox_read_at() is not None
    t = thread_of(led)
    assert t.pending_answer is ReplyDetail.ID and t.state is ThreadState.SENT
    (line,) = [x for x in EvidenceLog(tmp_path, "h").read() if x["step"] == "inbox"]
    assert line["detail"] == "id" and line["verified"] is True and line["decided_by"] == "rules"


async def test_a_no_record_reply_closes_the_thread(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    await run_with(brokers, tmp_path, led, {1: reply_mail("We could not find you in our records.")})
    assert thread_of(led).state is ThreadState.NO_RECORD


async def test_a_forged_or_unauthenticated_reply_changes_no_thread(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    forged = reply_mail("Your data has been removed.", auth=False)
    spoof = (MAIL / "07-spoofed.eml").read_bytes()
    unrelated = (MAIL / "06-unknown-sender.eml").read_bytes()
    before = thread_of(led).model_dump()
    run = await run_with(brokers, tmp_path, led, {1: forged, 2: spoof, 3: unrelated})
    after = thread_of(led)
    assert after.state is ThreadState.SENT and after.closed_at is None
    assert after.pending_answer is None and after.ask_at is None
    assert after.hold_at is not None  # the unverified "removed" only holds letters back
    assert {
        k: v
        for k, v in after.model_dump().items()
        if k not in ("hold_at", "reply_keys", "last_reply_at")
    } == {k: v for k, v in before.items() if k not in ("hold_at", "reply_keys", "last_reply_at")}
    assert run.complete


async def test_a_wrong_broker_ref_changes_nothing(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    raw = reply_mail("Please send a copy of your ID.").replace(PF.encode(), b"records.example.test")
    raw = raw.replace(b"[ref", b"[ref")  # same ref, but another broker's mail
    await run_with(brokers, tmp_path, led, {1: raw})
    assert thread_of(led).pending_answer is None


class CrashingState(InboxState):
    """Fails the first save after a mail is applied: the crash between apply and save."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.armed = True

    def save(self):
        if self.armed and self.last_uid > 0:
            self.armed = False
            raise RuntimeError("crash")
        super().save()


async def test_a_replay_after_a_crash_leaves_the_ledger_unchanged(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    msgs = {1: reply_mail("Please send a copy of your ID.")}
    evidence = EvidenceLog(tmp_path, "h")
    with pytest.raises(RuntimeError, match="crash"):
        await run_inbox(
            "h", box_of(msgs), agent(brokers), evidence, CrashingState(tmp_path, "h"), led
        )
    assert thread_of(led).pending_answer is ReplyDetail.ID
    assert led.inbox_read_at() is None  # never marked: the run did not finish
    snapshot = thread_of(led).model_dump()
    await run_inbox("h", box_of(msgs), agent(brokers), evidence, InboxState(tmp_path, "h"), led)
    after = thread_of(led).model_dump()
    assert after == snapshot  # the replay changed nothing


async def test_a_run_that_hits_the_cap_does_not_mark_the_inbox_read(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    msgs = {u: reply_mail("Thanks for writing.", msg_id=f"m{u}") for u in range(1, MAX_PER_RUN + 1)}
    run = await run_with(brokers, tmp_path, led, msgs)
    assert len(run.results) == MAX_PER_RUN and not run.complete
    assert led.inbox_read_at() is None
    run = await run_with(brokers, tmp_path, led, msgs)  # nothing new is left
    assert run.complete and led.inbox_read_at() is not None


async def test_a_stopped_run_does_not_mark_the_inbox_read(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    box = box_of({1: reply_mail("Thanks."), 2: reply_mail("x", msg_id="r-2")})
    box.fail_once.add(2)
    run = await run_inbox(
        "h", box, agent(brokers), EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h"), led
    )
    assert run.stopped_at == 2 and led.inbox_read_at() is None


class BrokenLedger:
    def __init__(self, error):
        self.error, self.marked = error, False

    def apply_reply(self, *a, **k):
        raise self.error

    def threads(self):
        return []

    def mark_inbox_read(self, now):
        self.marked = True


@pytest.mark.parametrize("error", [LedgerError("x"), LockHeld("x")])
async def test_a_ledger_failure_leaves_the_mail_unread(brokers, tmp_path, error):
    led = BrokenLedger(error)
    msgs = {1: reply_mail("Please send a copy of your ID.")}
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    run = await run_inbox("h", box_of(msgs), agent(brokers), evidence, state, led)
    assert run.ledger_failed and not led.marked and run.results == []
    assert InboxState(tmp_path, "h").load().last_uid == 0
    assert [x for x in evidence.read() if x["step"] == "inbox"] == []
    good = sent_ledger(tmp_path)  # the next run reads it again
    run = await run_inbox("h", box_of(msgs), agent(brokers), evidence, state, good)
    assert run.complete and thread_of(good).pending_answer is ReplyDetail.ID


async def test_a_ledger_failure_on_a_recheck_keeps_it_pending(brokers, tmp_path):
    msgs = {1: reply_mail("Hello there.")}
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    await run_inbox("h", box_of(msgs), agent(brokers), evidence, state)
    assert 1 in state.pending
    led = BrokenLedger(LedgerError("x"))
    run = await run_inbox("h", box_of(msgs), agent(brokers), evidence, state, led)
    assert run.ledger_failed and 1 in InboxState(tmp_path, "h").load().pending


# --- only clear wording closes or answers: every row through run_inbox and a real Ledger ---

R = ReplyKind
D = ReplyDetail
OPEN_ST, CONF, NOREC = ThreadState.SENT, ThreadState.CONFIRMED, ThreadState.NO_RECORD
# (body, kind, detail, thread state after the mail)
REPLIES = [
    ("We were unable to identify you.", R.UNKNOWN, None, OPEN_ST),
    (
        "Hello,\n\nWe were unable to identify you.\n\nRegards,\nAcme Privacy",
        R.UNKNOWN,
        None,
        OPEN_ST,
    ),
    ("We could not identify your record.", R.UNKNOWN, None, OPEN_ST),
    # the reviewed replies that wrongly closed a request
    (
        "We were unable to locate your record; please reply with your full name, age and address.",
        R.UNKNOWN,
        None,
        OPEN_ST,
    ),
    ("We could not find your listing. Can you send the URL?", R.UNKNOWN, None, OPEN_ST),
    ("We were unable to find you. Which city and state?", R.UNKNOWN, None, OPEN_ST),
    (
        "No record of your request in our portal; submit your request through our web form.",
        R.NEEDS_INFO,
        D.FORM,
        OPEN_ST,
    ),
    ("We could not find a request from you; use our online form.", R.NEEDS_INFO, D.FORM, OPEN_ST),
    ("We could not find a legal basis, we decline your request.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("We will not remove it. No record of an exemption.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("We were unable to find any law that requires deletion.", R.UNKNOWN, None, OPEN_ST),
    (
        "No record that you are a resident of a state with a law; we will keep the listing.",
        R.UNKNOWN,
        None,
        OPEN_ST,
    ),
    ("No matching exemption; request denied.", R.REJECTED, D.REFUSED, OPEN_ST),
    (
        "Your request is in progress. If we could not find a match we will tell you.",
        R.UNKNOWN,
        None,
        OPEN_ST,
    ),
    ("Ticket received. If unable to locate you, we may ask for details.", R.UNKNOWN, None, OPEN_ST),
    ("Click to confirm. If we could not find you, nothing happens.", R.UNKNOWN, None, OPEN_ST),
    (
        "We are a service provider and hold no records directly; contact the controller.",
        R.UNKNOWN,
        None,
        OPEN_ST,
    ),
    ("Bounce: 550 unable to find recipient.", R.UNKNOWN, None, OPEN_ST),
    ("Received. Once your listing has been removed we will email you.", R.UNKNOWN, None, OPEN_ST),
    ("You will get a notice when your data has been deleted.", R.UNKNOWN, None, OPEN_ST),
    (
        "Your email has been removed from our newsletter; we are still reviewing the deletion.",
        R.UNKNOWN,
        None,
        OPEN_ST,
    ),
    (
        "There is no need to send a photo ID; your listing has been removed.",
        R.CONFIRMED,
        None,
        CONF,
    ),
    ("We cannot remove it; we never ask for your date of birth.", R.REJECTED, D.REFUSED, OPEN_ST),
    # further broker wording, right and wrong
    ("We could not find a record for you.", R.REJECTED, D.NO_RECORD, NOREC),
    ("There is no record of you in our database.", R.REJECTED, D.NO_RECORD, NOREC),
    (
        "We received your note but are unable to locate any record matching it.",
        R.REJECTED,
        D.NO_RECORD,
        NOREC,
    ),
    (
        "Thank you. We could not find you. If you have questions, write to us.",
        R.REJECTED,
        D.NO_RECORD,
        NOREC,
    ),
    ("Your listing has been removed.", R.CONFIRMED, None, CONF),
    ("Good news: your data has been deleted from our systems.", R.CONFIRMED, None, CONF),
    ("Your opt-out is complete.", R.CONFIRMED, None, CONF),
    (
        "If you see your listing again, tell us; it has been removed for now.",
        R.UNKNOWN,  # "it" names nothing: no allowed subject
        None,
        OPEN_ST,
    ),
    ("After review, your listing has been removed.", R.UNKNOWN, None, OPEN_ST),
    ("Please send a copy of your ID.", R.NEEDS_INFO, D.ID, OPEN_ST),
    ("Send a driver's license, or fill in our online form.", R.NEEDS_INFO, D.ID, OPEN_ST),
    ("To proceed we need proof of identity.", R.NEEDS_INFO, D.ID, OPEN_ST),
    ("Please use our online form to opt out.", R.NEEDS_INFO, D.FORM, OPEN_ST),
    ("We need your date of birth.", R.NEEDS_INFO, D.DETAILS, OPEN_ST),
    ("If we need your date of birth we will write again.", R.UNKNOWN, None, OPEN_ST),
    ("We do not ask for a photo ID.", R.UNKNOWN, None, OPEN_ST),
    ("We are unable to remove this listing.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("You are not eligible for removal.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("We decline your request.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("If you are not eligible we will decline.", R.UNKNOWN, None, OPEN_ST),
    ("Thanks for writing. We will be in touch.", R.UNKNOWN, None, OPEN_ST),
    ("Your listing has been removed. We are still reviewing the rest.", R.UNKNOWN, None, OPEN_ST),
    ("Your email has been removed from our newsletter.", R.UNKNOWN, None, OPEN_ST),
    ("We will not remove it; use our online form.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("We have received your request.", R.AUTO_REPLY, None, OPEN_ST),
    ("We could not find you. Do you have another address?", R.UNKNOWN, None, OPEN_ST),
]
# The second review's replies: a kind of None means "any kind without an effect".
REPLIES += [
    (body, None, None, OPEN_ST)
    for body in (
        "Once your listing on Peoplefinder.com has been removed, you will receive an email.",
        "You will receive an email confirming that your data has been deleted.",
        "Please allow 45 days for confirmation that your information has been removed.",
        "A notice stating that your opt-out has been processed will be sent.",
        "None of your records have been removed.",
        "No data has been removed because the request was not signed.",
        "We cannot confirm that your data has been deleted.",
        "Your request has been removed from the queue.",
        "Your support ticket has been deleted.",
        "Your comment has been removed.",
        "One of your three listings has been removed. The others stay published.",
        "A similar listing has been removed by another user.",
        "If your record at example.com could not be matched or we could not find you there, "
        "we will write again.",
        "We could not find the email address you wrote to.",
        "We could not find an attachment.",
        "We could not find your signed authorization.",
        "We were unable to locate the page you linked to.",
        "There is no record in our system of your identity being verified.",
        "We have no record of receiving your opt-out.",
        "There is more than one person with this name and we were unable to find which one is you.",
        "We could not find you. Reply with your age and street.",
        "We were unable to locate you. Send us the page address.",
        "We could not find you. To search again we would need your middle name.",
        "---------- Forwarded message ---------\nFrom: Support\nSubject: Search\n\n"
        "We could not find you yet but are searching.",
        "Your name, address and your phone number have been removed.",
        "All records, including your date of birth, have been deleted.",
        "Listing removed. We may need to verify your identity for future requests.",
        "We may ask for additional information later.",
        "We may require proof of identity for some requests.",
        "Your photo ID was received, thank you.",
        "We will not remove your record until the 30 day period ends.",
        "You asked whether you are not eligible. You are eligible.",
        "There are partner sites we cannot remove ourselves, but ours is being deleted.",
        "We were unable to locate your record. Could you click the link to confirm your request",
    )
]
REPLIES += [
    (
        "Your data has been deleted. No additional information is required.",
        R.CONFIRMED,
        None,
        CONF,
    ),
    (
        "Your listing has been removed.\n\n----- Ticket history -----\n"
        "Support, 3 March 2026:\nPlease send a copy of your ID.",
        R.CONFIRMED,
        None,
        CONF,
    ),
    (
        "After a thorough search, we were unable to find any records for you.",
        R.REJECTED,
        D.NO_RECORD,
        NOREC,
    ),
    (
        "We cannot process your request without a copy of your ID.",
        R.NEEDS_INFO,
        D.ID,
        OPEN_ST,
    ),
    ("If you would like to opt out, please use our online form.", R.NEEDS_INFO, D.FORM, OPEN_ST),
    ("We have removed your listing.", R.CONFIRMED, None, CONF),
    ("We have deleted your information.", R.CONFIRMED, None, CONF),
    ("Your information was removed on March 3, 2026.", R.CONFIRMED, None, CONF),
    ("Your request has been denied.", R.REJECTED, D.REFUSED, OPEN_ST),
    ("Please fill out our opt-out form.", R.NEEDS_INFO, D.FORM, OPEN_ST),
]

# Made up before the patterns were written. Clear replies, as privacy teams write them.
CLEAR = {
    (R.CONFIRMED, None, CONF): (
        "Hi Avery,\n\nThank you for contacting us. Your information has been permanently deleted "
        "from our\ndatabase.\n\nKind regards,\nPrivacy Team",
        "Dear Avery Example,\nWe are writing to confirm that your profile has been removed from "
        "our website.\nSincerely,\nRecords Example",
        "As requested, we have deleted your personal information from our systems.",
        "Your opt-out request has been processed. No further action is needed on your part.",
        "Hello, your record was successfully removed. Please note that search engines may still "
        "show a cached copy for a few weeks.",
        "Your deletion request has been completed. If you have any other questions, please reply "
        "to this email.",
        "We've removed your listing from our site per your request.",
        "Your listing has now been removed from our public search results and will no longer "
        "appear on our site.",
        "This email is to confirm that all of your personal data has been erased as of "
        "12 March 2026.",
        "Your removal is complete! Have questions? Visit https://help.example.test/faq for help.",
        "Your profile has been suppressed and no further action is required.",
        "You have been removed from our database.",
    ),
    (R.REJECTED, D.NO_RECORD, NOREC): (
        "We searched our database and found no records matching your information.",
        "Unfortunately, we could not locate any information about you in our systems.",
        "We do not have any records for you.",
        "No records were found matching the information you provided.",
        "Hello,\n\nWe have no information about you in our database, so no further action is "
        "needed.\n\nThanks,\nSupport",
        "We were unable to find a listing for you on our site at this time.",
        "Thank you for your request. We couldn't find your profile in our database.",
        "Please be advised that we do not hold any personal data about you.",
    ),
    (R.NEEDS_INFO, D.ID, OPEN_ST): (
        "To verify your identity, please provide a copy of your driver's license.",
        "In order to process your request, we require a valid government-issued photo ID.",
        "Could you please send us a copy of your photo ID?",
        "Please reply to this email with a clear copy of your government ID so that we can "
        "verify your identity.",
        "A copy of your ID is required to process your request.",
    ),
    (R.NEEDS_INFO, D.FORM, OPEN_ST): (
        "Please submit your opt-out request through our online form at "
        "https://peoplefinder.example.test/optout.",
        "To opt out, please complete the opt-out form on our website.",
        "We do not accept requests by email. Please use our web form.",
        "All removal requests must be submitted through our online form.",
        "You can submit your request using our privacy request form.",
    ),
    (R.NEEDS_INFO, D.DETAILS, OPEN_ST): (
        "Please provide your date of birth so we can locate your record.",
        "We need additional information to process your request.",
        "Please reply with your full name, phone number and date of birth.",
    ),
    (R.REJECTED, D.REFUSED, OPEN_ST): (
        "Unfortunately, we are unable to honor your request.",
        "We regret to inform you that your request has been declined.",
        "We will not delete your information because it is public record.",
        "Your request does not qualify for removal.",
    ),
}
# Misleading ones: none may close the request or draw an answer.
MISLEADING = (
    "Your listing has been removed from our newsletter.",
    "Your listing has been removed. It will be back online within 30 days.",
    "Your listing has been marked for removal.",
    "Your listing has not been removed.",
    "Has your listing been removed?",
    "Your listing has been removed? Let us check.",
    "Your listing will be removed. Your data has been deleted from our test server.",
    "We will email you when:\n\nyour listing has been removed.",
    "Once the review ends...\nyour listing has been removed.",
    "When processed by Example Inc. your listing has been removed.",
    "If nothing is found; your listing has been removed.",
    "Your listing has been removed, but your profile is still online.",
    "Your listing has been removed. We still need a copy of your ID for the rest.",
    "Your listing has been removed. Please send a copy of your ID.",
    "Your listing has been removed. We cannot remove your profile.",
    "Your data has been deleted from your cart.",
    "Your duplicate listing has been removed.",
    "Some of your information has been removed.",
    "We have removed your message from the thread.",
    "We have removed your listing from the review list.",
    "We have not removed your listing.",
    "Your removal is complete when you click the link.",
    "Your opt-out is complete in 10 days.",
    'Our status page shows "Your listing has been removed." only at the end.',
    "Your request has been processed and is now with our legal team.",
    "> Please tell me that\nyour listing has been removed.",
    "Thanks, we are on it.\n\nFrom: Support\nSent: Monday\nTo: Avery\n\n"
    "Your listing has been removed.",
    "Thanks, we are on it.\n\nOn Monday, 2 March 2026, Privacy Desk\n<desk@example.test> wrote:\n"
    "We could not find you.",
    "We could not find you. We are searching our other databases and will be in touch.",
    "We could not find you, but your wife is listed.",
    "We could not find your payment.",
    "We could not find you in our list of verified requesters.",
    "We have no records showing that you opted out.",
    "No records were found to be inaccurate.",
    "We could not find your profile because the link was broken.",
    "We could not find any records. Your request is under review by a second team.",
    "We could not find a record for you. What name is on the listing?",
    "We do not have any records for you from before 2020.",
    "Please do not send a copy of your ID.",
    "Please send a copy of your ID only if we ask for it.",
    "Please never email a copy of your ID.",
    "Other sites may ask you to send a copy of your ID.",
    "Please keep a copy of your ID.",
    "A copy of your ID is not required to process your request.",
    "Please use our online form to restore your listing.",
    "Please use our online form to rate our service.",
    "You no longer need to use our online form.",
    "We need your date of birth to be removed from the form.",
    "We will not remove your listing without telling you.",
    "We cannot remove it any faster.",
    "Your request has been denied access to the old portal.",
    "We are unable to remove this listing from Google.",
)
# Written after the first run, to test the patterns once more.
MISLEADING += (
    "Hello we doubt your listing has been removed.",
    "Dear once processed, your listing has been removed.",
    "Your listing has been removed. Your profile was not.",
    "Your listing has been removed. This is a test message.",
    "Your listing has been removed. Two more are live.",
    "Your listing has been removed. Not really.",
    "Your listing has been removed. Payment of $20 is due.",
    "Your data has been deleted from our records on 12 March 2026 and restored on 13 March 2026.",
    "We could not find you. Spelling matters, so double check it.",
    "We could not find you. Try again with a middle initial.",
    "We could not find you. Are you sure?",
    "We could not find your data. Your request is open.",
    "We found no records for you. We found two for your husband.",
    "Your opt-out request has been processed and denied.",
    "Below is an old message.\n\nYour listing has been removed.",
    "Ticket 12 - comment by Sam, 1 March:\n\nWe could not find you.",
    "We cannot remove your listing. It is gone already.",
    "We need your date of birth. Never mind, we found it.",
    "Please send a copy of your ID to the court.",
    "Your request was rejected by our mail server.",
    "Ours has been deleted. Please send a copy of your ID.",
    "We cannot remove it. Ours is under review.",
    "> Your listing has been removed.\n\nKind regards",
)
CLEAR[R.CONFIRMED, None, CONF] += (
    "We have processed your opt-out request and your listing has been removed.",
    "Hi there,\n\nI can confirm that your listing has been removed.\n\nBest,\nSam",
    "Request ID: 48213\n\nYour opt-out request has been completed.\n\nRegards,\nSupport",
)
CLEAR[R.REJECTED, D.NO_RECORD, NOREC] += (
    "Our search did not return any results for you.",
    "Your name does not appear in our database.",
)
REPLIES += [(body, *want) for want, bodies in CLEAR.items() for body in bodies]
REPLIES += [(body, None, None, OPEN_ST) for body in MISLEADING]


@pytest.mark.parametrize(("body", "kind", "detail", "state"), REPLIES)
async def test_only_clear_wording_closes_or_answers(brokers, tmp_path, body, kind, detail, state):
    led = sent_ledger(tmp_path)
    run = await run_with(brokers, tmp_path, led, {1: reply_mail(body)})
    (r,) = run.results
    assert r.detail is detail
    assert r.kind is kind or (kind is None and r.kind is not R.CONFIRMED)
    assert thread_of(led).state is state
    assert thread_of(led).pending_answer is (None if detail is D.NO_RECORD else detail)


# Each body has no effect because of the one blocker named (no end mark, so the "any other
# finished sentence" rule does not catch it first; the question does have one).
@pytest.mark.parametrize(
    "other",
    ["Please write back", "Sorry, declined", "Still under review", "Two profiles online", "OK?"],
)
@pytest.mark.parametrize("clear", ["Your listing has been removed.", "We could not find you."])
def test_each_blocker_alone_holds_a_close(clear, other):
    assert detail_of("Re: x", clear) is D.NO_RECORD or classify_rules("Re: x", clear) is R.CONFIRMED
    for text in (f"{clear}\n\n{other}", f"{other}\n\n{clear}"):
        assert classify_rules("Re: x", text) is not R.CONFIRMED
        assert detail_of("Re: x", text) is None


def test_a_refusal_or_an_ask_beside_a_completion_does_neither():
    for other in ("We decline your request.", "Please send a copy of your ID."):
        text = f"Your listing has been removed. {other}"
        assert classify_rules("Re: x", other) in (R.REJECTED, R.NEEDS_INFO)
        assert classify_rules("Re: x", text) is R.UNKNOWN


def test_the_subject_alone_has_no_effect():
    assert classify_rules("Your listing has been removed.", "See our website.") is R.UNKNOWN


def test_a_mail_cut_at_the_cap_has_no_effect():
    text = "Your listing has been removed.\n\n"
    assert classify_rules("Re: x", text + "x" * (TEXT_CAP - len(text))) is R.CONFIRMED
    assert classify_rules("Re: x", text + "x" * (TEXT_CAP - len(text) + 1)) is R.UNKNOWN


@pytest.mark.parametrize(
    ("html", "kind"),
    [
        (
            "<h1>Request update</h1><p>Dear Avery,</p><p>Your listing has been\n removed from "
            "<b>our</b> site.</p><p>Thanks,<br>Sam</p>",
            R.CONFIRMED,
        ),
        (
            "<div>We are on it.</div><div>On Mon, 2 Mar 2026 Sam wrote:<br></div>"
            "<div>Your listing has been removed.</div>",
            R.UNKNOWN,
        ),
        ("<p>On it</p><blockquote>Your listing has been removed.</blockquote>", R.UNKNOWN),
    ],
)
def test_html_paragraphs_and_history(html, kind):
    assert classify_rules("Re: x", visible_text(msg_of(mime(None, html)))) is kind


# Which replies, with "Click the link to confirm your request: <link>" below them, had the
# link opened at commit a8d8fdf: the first 8 hex digits of each body's sha256, made by running
# that commit's code. No other reply may open one; a new row that did not open one then stays
# out of this list.
_OPENED = """
    0140eb4e 09624f8b 0d366bf5 1e85270c 1fc26377 28fae0ec 38d9cc43 3a241847 3aacf6f5
    46523948 4a2e2633 4ac79fdb 59f56ccb 5f6eea37 5ff8be9e 6fafa415 71253f70 78ba6a3a
    7aa18e93 7b90b919 7d4f6a4e 82b39520 832e1aed 8ddad1a5 92b667bd 9bd993d1 aca9f4aa
    b73e7c3e bbd84214 c8477a17 ce25c9a4 d6c5fbd6 dd01d394 e2055cc0 e632bc6f ec3e5e4f
    f2ec722a f8d3bc87
"""
OPENED_AT_A8D8FDF = frozenset(_OPENED.split())


@pytest.mark.parametrize("with_html", [False, True])
async def test_no_reply_opens_a_link_that_stayed_shut_before(brokers, with_html):
    opened = 0
    for body in [row[0] for row in REPLIES]:
        before = hashlib.sha256(body.encode()).hexdigest()[:8] in OPENED_AT_A8D8FDF
        for tail in ("Confirm:", "Click the link to confirm your request:"):
            html = f"<p>{body}</p><p>{tail} <a href='{LINK}'>Confirm</a></p>" if with_html else None
            _, client = await open_with_refs(brokers, mime(f"{body}\n\n{tail} {LINK}", html))
            assert not client.requested or (before and tail.startswith("Click")), body
            opened += len(client.requested)
    assert opened > 10  # the comparison is not empty


async def test_an_ask_in_older_mail_keeps_the_link_shut(brokers):
    body = f"{ASK}\nConfirm: {LINK}\n\n"
    history = "From: Support\nSent: Monday\n\n"
    r, client = await open_with_refs(brokers, mime(f"{body}{history}Thanks."))
    assert len(client.requested) == 1
    r, client = await open_with_refs(brokers, mime(f"{body}{history}Please send a photo ID."))
    assert r.kind is R.NEEDS_CONFIRMATION and r.link_reason == "ambiguous mail"
    assert client.requested == []


async def test_an_opened_link_is_logged_even_when_the_ledger_then_raises(brokers, tmp_path):
    body = f"Please click the link to confirm your request:\n{CONFIRM_LINK}\n"
    raw = reply_mail(body)
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)
    client = FakeClient()
    opener = LinkOpener(sending_enabled=True, client=client)
    ag = InboxAgent(brokers, opener, None, authserv_id=AUTHSERV)
    run = await run_inbox("h", box_of({1: raw}), ag, evidence, state, BrokenLedger(LockHeld("x")))
    assert run.ledger_failed and len(client.requested) == 1
    (line,) = [x for x in evidence.read() if x["step"] == "inbox"]
    assert line["link_status"] == "opened"
    # read again next run: the marker stops a second opening
    again = await run_inbox("h", box_of({1: raw}), ag, evidence, state, Ledger(tmp_path, "h"))
    assert len(client.requested) == 1 and again.results[0].link_status is LinkStatus.FAILED


@pytest.mark.parametrize("filler", [" ", "\t"])
def test_a_long_run_of_blanks_does_not_hang_the_rules(filler):
    import time

    body = "Your listing has been removed.\n" + filler * 40_000 + "x"
    start = time.monotonic()
    classify_rules("Re: x", body)
    detail_of("Re: x", body)
    assert time.monotonic() - start < 2


# --- a confirmation mail with no ref, tied to the one open recent request ----------------

NO_REF_SUBJECT = "Please confirm your opt-out request"
OTHER_REF = "aaaaaaaaaa"


SENT_AT = NOW - timedelta(days=2)


def no_ref_mail(body: str = f"{ASK}\nConfirm: {LINK}\n", *, date: str | None = None) -> bytes:
    """A no-ref confirmation mail, dated ``date`` (a Date header value; NOW by default,
    an empty string for no Date header)."""
    raw = mime(body, subject=NO_REF_SUBJECT)
    date = format_datetime(NOW) if date is None else date
    return (f"Date: {date}\r\n".encode() + raw) if date else raw


def fresh_no_ref_mail() -> bytes:
    """Dated just after now, for run_inbox tests whose sends carry the real clock."""
    return no_ref_mail(date=format_datetime(datetime.now(UTC) + timedelta(minutes=1)))


def one_open(ref: str = REF, at: datetime = SENT_AT, broker: str = OPEN):
    return {broker: {ref: at}}


async def handle_recent(brokers, raw, recent, *, sending=True):
    client = FakeClient()
    r = await agent(brokers, sending=sending, fetcher=client).handle(
        "h", InboundMail(1, raw), sent_refs=SENT, recent_requests=recent
    )
    return r, client


async def test_a_no_ref_confirmation_opens_for_the_one_open_recent_request(brokers):
    r, client = await handle_recent(brokers, no_ref_mail(), one_open())
    assert r.ref is None and r.matched_ref == REF
    assert r.link_status is LinkStatus.OPENED and client.requested == [(LINK, PF)]


@pytest.mark.parametrize(
    ("recent", "reason"),
    [
        ({OPEN: {REF: SENT_AT, OTHER_REF: SENT_AT}}, "no ref and more than one open request"),
        ({}, "no ref and no recent request"),
        (one_open(broker="records-example"), "no ref and no recent request"),  # another broker
        (None, "no ref and no recent request"),
    ],
)
async def test_a_no_ref_confirmation_needs_exactly_one_open_request(brokers, recent, reason):
    r, client = await handle_recent(brokers, no_ref_mail(), recent)
    assert r.link_status is LinkStatus.NO_LINK and r.link_reason == reason
    assert r.matched_ref is None and client.requested == []


async def test_a_no_ref_confirmation_still_needs_an_authenticated_sender(brokers):
    raw = no_ref_mail().replace((DMARC_PASS + "\r\n").encode(), b"")
    r, client = await handle_recent(brokers, raw, one_open())
    assert r.verified is False and r.link_status is LinkStatus.SKIPPED
    assert client.requested == []


@pytest.mark.parametrize(
    "body",
    [
        f"{ASK}\nConfirm: {LINK}\nTo undo this, contact us.\n",  # a bad word
        f"{ASK}\nConfirm: {LINK}\nOr: https://{PF}/optout/confirm?token=fict-0003\n",  # two links
        f"{ASK}\nConfirm: https://evil.test/optout/confirm?token=x\n",  # off the domain
        f"{ASK}\nSee: https://{PF}/optout/status?token=x\n",  # no confirm signal
    ],
)
async def test_a_no_ref_confirmation_keeps_every_other_link_rule(brokers, body):
    r, client = await handle_recent(brokers, no_ref_mail(body), one_open())
    assert r.link_status is LinkStatus.NO_LINK and client.requested == []


async def test_a_no_ref_confirmation_waits_for_the_send_gate(brokers):
    r, client = await handle_recent(brokers, no_ref_mail(), one_open(), sending=False)
    assert r.link_status is LinkStatus.HELD and r.matched_ref == REF and client.requested == []


async def test_a_mail_with_a_ref_is_never_matched_another_way(brokers):
    """A ref that is not ours stays "no matching request", even with one open request."""
    raw = mime(f"{ASK}\nConfirm: {LINK}\n", subject="Re: request [ref 0123456789]")
    r, client = await handle_recent(brokers, raw, one_open())
    assert r.link_reason == "no matching request" and client.requested == []


def _sent_line(evidence: EvidenceLog, ref: str, at: datetime, *, letter=None, broker=OPEN):
    line = {
        "at": at.isoformat(),
        "household_id": evidence.household_id,
        "step": "outbox",
        "person_id": "p1",
        "broker_id": broker,
        "listing_key": ref + "000000",
        "status": "sent",
    }
    if letter:
        line["letter"] = letter
    evidence.path.parent.mkdir(parents=True, exist_ok=True)
    with evidence.path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def test_recent_requests_are_the_last_45_days_of_sends(tmp_path):
    from datetime import timedelta

    from dbr.agents.inbox import UNREFERENCED_LINK_DAYS, read_recent_requests

    assert UNREFERENCED_LINK_DAYS == 45
    evidence = EvidenceLog(tmp_path, "h")
    _sent_line(evidence, REF, NOW - timedelta(days=10))
    _sent_line(evidence, OTHER_REF, NOW - timedelta(days=46))  # too old
    _sent_line(evidence, "bbbbbbbbbb", NOW - timedelta(days=60))
    _sent_line(evidence, "bbbbbbbbbb", NOW - timedelta(days=5), letter="reminder")  # recent
    _sent_line(evidence, "cccccccccc", NOW - timedelta(days=1), broker="records-example")
    assert read_recent_requests(evidence, NOW) == {
        OPEN: {REF: NOW - timedelta(days=10), "bbbbbbbbbb": NOW - timedelta(days=5)},
        "records-example": {"cccccccccc": NOW - timedelta(days=1)},
    }


class _Threads:
    def __init__(self, threads=(), error=None):
        self._threads, self._error = list(threads), error

    def threads(self):
        if self._error:
            raise self._error
        return self._threads


def test_recent_requests_leave_out_closed_threads_and_an_unreadable_ledger(tmp_path):
    from datetime import timedelta

    from dbr.agents.inbox import read_recent_requests
    from dbr.ledger import Thread

    evidence = EvidenceLog(tmp_path, "h")
    _sent_line(evidence, REF, NOW - timedelta(days=3))
    _sent_line(evidence, OTHER_REF, NOW - timedelta(days=3))
    closed = Thread(
        key=OTHER_REF + "000000",
        person_id="p1",
        broker_id=OPEN,
        kind=LetterKind.LISTING,
        state=ThreadState.CONFIRMED,
    )
    assert read_recent_requests(evidence, NOW, _Threads([closed])) == {
        OPEN: {REF: NOW - timedelta(days=3)}
    }
    assert read_recent_requests(evidence, NOW, _Threads(error=LedgerError("x"))) == {}


async def test_run_inbox_opens_a_no_ref_link_and_records_the_matched_request(brokers, tmp_path):
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)  # sent just now, by EvidenceLog's own clock
    client = FakeClient()
    run = await run_inbox(
        "h",
        box_of({1: fresh_no_ref_mail()}),
        agent(brokers, sending=True, fetcher=client),
        evidence,
        state,
    )
    [r] = run.results
    assert r.link_status is LinkStatus.OPENED and r.matched_ref == REF and r.ref is None
    [line] = [x for x in evidence.read() if x["step"] == "inbox"]
    assert line["matched_ref"] == REF and line["ref"] is None
    assert client.requested == [(LINK, PF)]


async def test_run_inbox_leaves_a_no_ref_link_when_two_requests_are_open(brokers, tmp_path):
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)
    record_sent(evidence, OTHER_REF)
    client = FakeClient()
    run = await run_inbox(
        "h",
        box_of({1: fresh_no_ref_mail()}),
        agent(brokers, sending=True, fetcher=client),
        evidence,
        state,
    )
    [r] = run.results
    assert r.link_status is LinkStatus.NO_LINK and r.matched_ref is None
    assert client.requested == []


# --- a no-ref mail's date must fit the request; one no-ref link per request -------------


@pytest.mark.parametrize(
    ("date", "reason"),
    [
        ("", "no ref and no readable mail date"),
        ("not a date", "no ref and no readable mail date"),
        ("Mon, 02 Mar 2026 12:00:00 -0000", "no ref and no readable mail date"),  # no zone
        (
            format_datetime(SENT_AT - timedelta(minutes=1)),
            "no ref and the mail date does not fit the request",
        ),
        (
            format_datetime(SENT_AT + timedelta(days=45, minutes=1)),
            "no ref and the mail date does not fit the request",
        ),
    ],
)
async def test_a_no_ref_confirmation_needs_a_mail_date_that_fits_the_request(brokers, date, reason):
    r, client = await handle_recent(brokers, no_ref_mail(date=date), one_open())
    assert r.link_status is LinkStatus.NO_LINK and r.link_reason == reason
    assert r.matched_ref is None and client.requested == []


@pytest.mark.parametrize("delta", [timedelta(0), timedelta(days=45)])
async def test_a_no_ref_confirmation_opens_on_the_edges_of_the_window(brokers, delta):
    r, client = await handle_recent(
        brokers, no_ref_mail(date=format_datetime(SENT_AT + delta)), one_open()
    )
    assert r.link_status is LinkStatus.OPENED and client.requested == [(LINK, PF)]


async def test_a_no_ref_confirmation_with_two_date_headers_opens_nothing(brokers):
    raw = f"Date: {format_datetime(NOW)}\r\n".encode() + no_ref_mail()
    r, client = await handle_recent(brokers, raw, one_open())
    assert r.link_reason == "no ref and no readable mail date" and client.requested == []


async def test_the_readers_internaldate_is_preferred_over_the_date_header(brokers):
    """An old mail with a new Date header is still old; a mail with no Date header but an
    INTERNALDATE that fits opens."""
    client = FakeClient()
    ag = agent(brokers, sending=True, fetcher=client)
    old = InboundMail(1, no_ref_mail(), received_at=SENT_AT - timedelta(days=1))
    r = await ag.handle("h", old, sent_refs=SENT, recent_requests=one_open())
    assert r.link_reason == "no ref and the mail date does not fit the request"
    assert client.requested == []
    fits = InboundMail(2, no_ref_mail(date=""), received_at=NOW)
    r = await ag.handle("h", fits, sent_refs=SENT, recent_requests=one_open())
    assert r.link_status is LinkStatus.OPENED and client.requested == [(LINK, PF)]


async def test_an_old_no_ref_mail_read_again_is_not_tied_to_a_new_request(brokers, tmp_path):
    """After a UIDVALIDITY reset old mail is read again: a no-ref confirmation older than
    the one open request opens nothing."""
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)  # sent just now
    old = no_ref_mail(date=format_datetime(datetime.now(UTC) - timedelta(days=30)))
    client = FakeClient()
    run = await run_inbox(
        "h", box_of({1: old}), agent(brokers, sending=True, fetcher=client), evidence, state
    )
    [r] = run.results
    assert r.link_reason == "no ref and the mail date does not fit the request"
    assert client.requested == []


async def test_a_no_ref_reply_reaches_the_ledger_and_opens_only_one_link(brokers, tmp_path):
    led = sent_ledger(tmp_path)
    evidence, state = EvidenceLog(tmp_path, "h"), InboxState(tmp_path, "h")
    record_sent(evidence)
    first = fresh_no_ref_mail()
    second = first.replace(b"<m-1@", b"<m-2@")
    client = FakeClient()
    run = await run_inbox(
        "h",
        box_of({1: first, 2: second}),
        agent(brokers, sending=True, fetcher=client),
        evidence,
        state,
        led,
    )
    r1, r2 = run.results
    assert r1.link_status is LinkStatus.OPENED and r1.matched_ref == REF
    assert r2.link_status is LinkStatus.NO_LINK and r2.matched_ref == REF
    assert r2.link_reason == "no ref and a link was already opened for that request"
    assert client.requested == [(LINK, PF)]
    t = thread_of(led)
    assert {r1.message_key, r2.message_key} <= set(t.reply_keys) and t.hold_at is not None
    # the marker is saved: a later run keeps the second link shut too
    third = first.replace(b"<m-1@", b"<m-3@")
    again = await run_inbox(
        "h",
        box_of({1: first, 2: second, 3: third}),
        agent(brokers, sending=True, fetcher=client),
        evidence,
        InboxState(tmp_path, "h"),
        led,
    )
    assert again.results[-1].link_reason == "no ref and a link was already opened for that request"
    assert client.requested == [(LINK, PF)]
