"""SMTP transport, against fake smtplib classes: no mail server is contacted."""

import hashlib
import smtplib
import ssl
import traceback

import pytest

from dbr.config import Settings
from dbr.mail import MailError
from dbr.mail.smtp import SmtpTransport, from_settings

PASSWORD = "s3cret-test-password"


class FakeSMTP:
    offer_starttls = True
    login_error: Exception | None = None
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.init_context = host, port, timeout, context
        self.calls: list[str] = []
        self.sent = None
        self.starttls_context = None
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def ehlo(self, name=""):
        self.calls.append("ehlo")

    def has_extn(self, name):
        return name.lower() == "starttls" and self.offer_starttls

    def starttls(self, context=None):
        self.starttls_context = context
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append("login")
        if self.login_error is not None:
            raise self.login_error

    def send_message(self, msg):
        self.calls.append("send")
        self.sent = msg


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.offer_starttls = True
    FakeSMTP.login_error = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)


def transport(port=587) -> SmtpTransport:
    return SmtpTransport(
        host="mail.example.test",
        port=port,
        username="removals@example.test",
        password=PASSWORD,
        from_address="removals@example.test",
    )


async def send(t: SmtpTransport, **kw) -> str:
    args = {
        "to": "privacy@peoplefinder.example.test",
        "subject": "Personal information deletion request (X) [ref 0123456789]",
        "body": "Hello,\n\nPlease remove my listing.\n",
        "reply_to": "removals@example.test",
    }
    args.update(kw)
    return await t.send(**args)


async def test_starttls_is_required_and_verifies_certificates():
    msg_id = await send(transport())
    (smtp,) = FakeSMTP.instances
    assert type(smtp) is FakeSMTP and smtp.port == 587
    assert smtp.calls.index("starttls") < smtp.calls.index("login") < smtp.calls.index("send")
    ctx = smtp.starttls_context
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname
    sent_id = str(smtp.sent["Message-ID"])
    assert sent_id.startswith("<") and sent_id.endswith("@example.test>")  # for delivery
    # the caller only gets an opaque id: no alias address or domain
    assert msg_id == hashlib.sha256(sent_id.encode()).hexdigest()[:16]
    assert "@" not in msg_id and "example" not in msg_id


async def test_message_headers_and_plain_text_body():
    msg_id = await send(transport())
    msg = FakeSMTP.instances[0].sent
    assert msg["From"] == "removals@example.test"
    assert msg["To"] == "privacy@peoplefinder.example.test"
    assert msg["Reply-To"] == "removals@example.test"
    assert msg["Subject"].endswith("[ref 0123456789]")
    assert msg["Date"]
    assert hashlib.sha256(str(msg["Message-ID"]).encode()).hexdigest()[:16] == msg_id
    assert msg.get_content_type() == "text/plain"
    assert "Please remove my listing." in msg.get_content()


async def test_no_reply_to_header_when_none():
    await send(transport(), reply_to=None)
    assert "Reply-To" not in FakeSMTP.instances[0].sent


async def test_port_465_uses_implicit_tls():
    await send(transport(port=465))
    (smtp,) = FakeSMTP.instances
    assert type(smtp) is FakeSMTPSSL and "starttls" not in smtp.calls
    assert smtp.init_context.verify_mode is ssl.CERT_REQUIRED
    assert "send" in smtp.calls


async def test_no_starttls_means_no_send():
    FakeSMTP.offer_starttls = False
    with pytest.raises(MailError, match="STARTTLS"):
        await send(transport())
    (smtp,) = FakeSMTP.instances
    assert "login" not in smtp.calls and "send" not in smtp.calls and smtp.sent is None


@pytest.mark.parametrize("field", ["to", "subject", "reply_to"])
@pytest.mark.parametrize("bad", ["x\r\nBcc: someone@elsewhere.test", "x\nBcc: a@b.test", "x\r"])
async def test_header_injection_is_rejected(field, bad):
    with pytest.raises(ValueError):
        await send(transport(), **{field: bad})
    assert FakeSMTP.instances == []  # never connected


def test_from_address_with_newline_is_rejected():
    with pytest.raises(ValueError):
        SmtpTransport("mail.example.test", 587, "u", PASSWORD, "a@example.test\r\nBcc: x@y.test")


async def test_password_never_in_exception_text():
    FakeSMTP.login_error = smtplib.SMTPAuthenticationError(
        535, f"bad login for removals@example.test with {PASSWORD}".encode()
    )
    with pytest.raises(MailError) as info:
        await send(transport())
    exc = info.value
    text = str(exc) + repr(exc) + "".join(traceback.format_exception(exc))
    assert PASSWORD not in text
    assert exc.__cause__ is None and exc.__context__ is None


async def test_connection_error_is_wrapped_without_details(monkeypatch):
    def refuse(*a, **kw):
        raise ConnectionRefusedError(f"refused {PASSWORD}")

    monkeypatch.setattr(smtplib, "SMTP", refuse)
    with pytest.raises(MailError) as info:
        await send(transport())
    assert "ConnectionRefusedError" in str(info.value)
    assert PASSWORD not in "".join(traceback.format_exception(info.value))


def test_password_not_in_transport_repr():
    assert PASSWORD not in repr(transport())


def test_from_settings_needs_host_login_and_alias(household):
    env = {
        "DBR_SMTP_HOST": "mail.example.test",
        "DBR_SMTP_USERNAME": "removals@example.test",
        "DBR_SMTP_PASSWORD": PASSWORD,
    }
    t = from_settings(Settings.from_env(env), household)
    assert isinstance(t, SmtpTransport)
    assert t.from_address == household.contact_email and t.port == 587
    for missing in env:
        partial = {k: v for k, v in env.items() if k != missing}
        assert from_settings(Settings.from_env(partial), household) is None
    no_alias = household.model_copy(update={"contact_email": None})
    assert from_settings(Settings.from_env(env), no_alias) is None


async def test_outbox_with_smtp_and_gate_off_sends_nothing(tmp_path):
    from dbr.evidence import EvidenceLog
    from dbr.models import ActionStatus, Channel, LegalBasis, RemovalAction
    from dbr.outbox import Outbox

    action = RemovalAction(
        household_id="h",
        person_id="p",
        broker_id="b",
        listing_key="k",
        channel=Channel.EMAIL,
        legal_basis=LegalBasis.VOLUNTARY,
        to="privacy@peoplefinder.example.test",
        subject="s",
        body="b",
    )
    off = Outbox(sending_enabled=False, evidence=EvidenceLog(tmp_path, "h"), email=transport())
    assert (await off.dispatch(action)).status is ActionStatus.HELD
    assert FakeSMTP.instances == []
    on = Outbox(sending_enabled=True, evidence=EvidenceLog(tmp_path, "h"), email=transport())
    res = await on.dispatch(action)
    assert res.status is ActionStatus.SENT and len(FakeSMTP.instances) == 1
    # the recorded reason (and so the evidence log) never shows the alias address
    assert "@" not in res.status_reason and "example.test" not in res.status_reason
    lines = EvidenceLog(tmp_path, "h").read()
    assert all("@" not in str(x.get("status_reason")) for x in lines)


async def test_gmail_settings_send_over_starttls_on_587(household):
    env = {
        "DBR_SMTP_HOST": "smtp.gmail.com",
        "DBR_SMTP_USERNAME": "removals@example.test",
        "DBR_SMTP_PASSWORD": PASSWORD,
    }
    t = from_settings(Settings.from_env(env), household)
    assert t is not None
    await send(t)
    (smtp,) = FakeSMTP.instances
    assert type(smtp) is FakeSMTP and (smtp.host, smtp.port) == ("smtp.gmail.com", 587)
    assert smtp.calls.index("starttls") < smtp.calls.index("login") < smtp.calls.index("send")
    assert smtp.starttls_context.verify_mode is ssl.CERT_REQUIRED


# --- the provider's sending limit (ported from f-ck_data_brokers' outbound.py) ------------


@pytest.mark.parametrize(
    ("answer", "limited"),
    [
        ((451, b"4.7.1 Try again later"), True),
        ((421, b"Service not available"), True),
        ((550, b"5.7.1 Daily sending quota exceeded"), True),
        ((521, "Spamschutz: Der Versand ist auf 50 E-Mails pro Stunde begrenzt"), True),
        ((550, b"5.1.1 The email account that you tried to reach does not exist"), False),
        ((553, b"5.1.3 Invalid address"), False),
        ("not a tuple", False),
    ],
)
def test_sending_limit_reads_the_server_answer(answer, limited):
    from dbr.mail.smtp import sending_limit

    assert sending_limit(answer) is limited


def test_limited_reads_smtp_errors():
    from dbr.mail.smtp import limited

    refused = smtplib.SMTPRecipientsRefused({"p@x.test": (450, b"4.2.1 rate limited")})
    assert limited(refused)
    gone = smtplib.SMTPRecipientsRefused({"p@x.test": (550, b"5.1.1 user unknown")})
    assert not limited(gone)
    assert limited(smtplib.SMTPDataError(452, b"Too many emails sent today"))
    assert limited(smtplib.SMTPSenderRefused(451, b"Throttled", "from@x.test"))
    assert not limited(smtplib.SMTPDataError(554, b"Message rejected"))
    assert not limited(ConnectionError("down"))


async def test_a_provider_limit_is_raised_as_sending_limit_without_the_server_text(monkeypatch):
    from dbr.mail import SendingLimit

    def refuse(self, msg):
        raise smtplib.SMTPDataError(452, f"quota exceeded for {PASSWORD}".encode())

    monkeypatch.setattr(FakeSMTP, "send_message", refuse)
    with pytest.raises(SendingLimit) as caught:
        await send(transport())
    assert PASSWORD not in str(caught.value) and "quota" not in str(caught.value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


async def test_an_unknown_recipient_is_an_ordinary_failure(monkeypatch):
    from dbr.mail import SendingLimit

    def refuse(self, msg):
        raise smtplib.SMTPRecipientsRefused({"x@broker.test": (550, b"5.1.1 user unknown")})

    monkeypatch.setattr(FakeSMTP, "send_message", refuse)
    with pytest.raises(MailError) as caught:
        await send(transport())
    assert not isinstance(caught.value, SendingLimit)
