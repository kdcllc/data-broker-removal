"""Mailbox readers. The IMAP reader runs against a fake IMAP4_SSL: no server is contacted."""

import imaplib
import ssl
import traceback

import pytest

from dbr.config import Settings
from dbr.mail import MailError
from dbr.mail.imap import (
    MAX_PER_RUN,
    SEARCH_BATCH,
    DirectoryMailbox,
    FetchBatch,
    ImapReader,
    InboundMail,
)

from .conftest import FIXTURES

PASSWORD = "imap-s3cret-test"


def raw(n: int) -> bytes:
    return f"From: a@example.test\r\nSubject: m{n}\r\n\r\nbody {n}\r\n".encode()


class FakeIMAP:
    messages: dict[int, bytes] = {}
    instances: list["FakeIMAP"] = []
    login_error: Exception | None = None
    fail_once: set[int] = set()  # UIDs whose next FETCH answers NO
    uidvalidity: int = 1700000001

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host, self.port, self.ssl_context = host, port, ssl_context
        self.calls: list[tuple] = []
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.calls.append(("login", user))
        if self.login_error is not None:
            raise self.login_error
        return "OK", [b"logged in"]

    def select(self, mailbox="INBOX", readonly=False):
        self.calls.append(("select", mailbox, readonly))
        self._untagged = {"UIDVALIDITY": [str(self.uidvalidity).encode()]}
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        return code, self._untagged.pop(code.upper(), [None])

    def uid(self, command, *args):
        self.calls.append(("uid", command.upper(), *args))
        if command.upper() == "SEARCH":
            uid_set = args[-1].split()[1]
            if uid_set.endswith(":*"):
                lo = int(uid_set.split(":")[0])
                hits = [u for u in sorted(self.messages) if u >= lo]
                if not hits and self.messages:  # real servers answer "N:*" with the last one
                    hits = [max(self.messages)]
            else:
                asked = {int(x) for x in uid_set.split(",")}
                hits = [u for u in sorted(self.messages) if u in asked]
            return "OK", [" ".join(str(u) for u in hits).encode()]
        if command.upper() == "FETCH":
            u = int(args[0])
            if u in FakeIMAP.fail_once:
                FakeIMAP.fail_once.discard(u)
                return "NO", [b"temporary failure"]
            if u not in self.messages:
                return "OK", [None]
            return "OK", [(f"{u} (UID {u} BODY[] {{10}}".encode(), self.messages[u]), b")"]
        raise AssertionError(f"unexpected UID {command}")

    def store(self, *a):
        raise AssertionError("the reader must never change flags")

    def expunge(self, *a):
        raise AssertionError("the reader must never delete")

    def copy(self, *a):
        raise AssertionError("the reader must never move mail")

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", [b""]


@pytest.fixture(autouse=True)
def fake_imap(monkeypatch):
    FakeIMAP.instances = []
    FakeIMAP.messages = {u: raw(u) for u in (3, 4, 7)}
    FakeIMAP.login_error = None
    FakeIMAP.fail_once = set()
    FakeIMAP.uidvalidity = 1700000001
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)


def reader() -> ImapReader:
    return ImapReader("mail.example.test", 993, "removals@example.test", PASSWORD)


async def test_reads_read_only_with_peek_and_a_verifying_context():
    batch = await reader().fetch_new(0)
    assert isinstance(batch, FetchBatch) and batch.failed is None
    mails = batch.mails
    assert [m.uid for m in mails] == [3, 4, 7]
    assert mails[0].raw == raw(3)
    (conn,) = FakeIMAP.instances
    assert ("select", "INBOX", True) in conn.calls
    fetches = [c for c in conn.calls if c[:2] == ("uid", "FETCH")]
    assert fetches and all(c[3] == "(BODY.PEEK[])" for c in fetches)
    assert conn.ssl_context.verify_mode is ssl.CERT_REQUIRED and conn.ssl_context.check_hostname
    assert conn.calls[-1] == ("logout",)


async def test_fetches_only_after_the_saved_uid():
    assert [m.uid for m in (await reader().fetch_new(4)).mails] == [7]
    # "8:*" makes a real server return the last message (7): it must be dropped
    assert (await reader().fetch_new(7)).mails == []


async def test_caps_messages_per_run(monkeypatch):
    FakeIMAP.messages = {u: raw(u) for u in range(1, MAX_PER_RUN + 51)}
    mails = (await reader().fetch_new(0)).mails
    assert MAX_PER_RUN == 200
    assert [m.uid for m in mails] == list(range(1, MAX_PER_RUN + 1))  # oldest first


async def test_fetch_uids_rereads_given_messages_and_names_the_missing_ones():
    batch = await reader().fetch_uids([7, 3, 99])
    assert [m.uid for m in batch.mails] == [3, 7]
    assert batch.missing == {99}


async def test_fetch_uids_reads_every_requested_uid_in_batches():
    FakeIMAP.messages = {u: raw(u) for u in range(1, 451)}
    batch = await reader().fetch_uids([*range(1, 451), 1000, 1001])
    assert [m.uid for m in batch.mails] == list(range(1, 451))  # no cap, nothing dropped
    assert batch.missing == {1000, 1001}
    (conn,) = FakeIMAP.instances
    searches = [c for c in conn.calls if c[:2] == ("uid", "SEARCH")]
    assert len(searches) == -(-452 // SEARCH_BATCH) and len(searches) > 1
    assert all(len(c[-1].split()[1].split(",")) <= SEARCH_BATCH for c in searches)


async def test_a_failed_recheck_fetch_is_neither_returned_nor_missing():
    FakeIMAP.fail_once = {4}
    batch = await reader().fetch_uids([3, 4])
    assert [m.uid for m in batch.mails] == [3] and batch.missing == set()
    assert batch.failed == 4


async def test_a_failed_fetch_stops_new_mail_at_that_uid():
    FakeIMAP.fail_once = {4}
    batch = await reader().fetch_new(0)
    assert [m.uid for m in batch.mails] == [3] and batch.failed == 4
    again = await reader().fetch_new(3)  # the next run retries it
    assert [m.uid for m in again.mails] == [4, 7] and again.failed is None


async def test_an_empty_fetch_also_stops_new_mail():
    FakeIMAP.messages = {3: raw(3), 4: raw(4)}

    real_uid = FakeIMAP.uid

    def empty_for_4(self, command, *args):
        if command.upper() == "FETCH" and args[0] == "4":
            return "OK", [None]
        return real_uid(self, command, *args)

    FakeIMAP.uid = empty_for_4
    try:
        batch = await reader().fetch_new(0)
    finally:
        FakeIMAP.uid = real_uid
    assert [m.uid for m in batch.mails] == [3] and batch.failed == 4


async def test_uidvalidity_is_read_from_the_select_response():
    assert (await reader().fetch_new(0)).uidvalidity == 1700000001
    FakeIMAP.uidvalidity = 42
    assert (await reader().fetch_uids([3])).uidvalidity == 42


async def test_login_failure_hides_the_password():
    FakeIMAP.login_error = imaplib.IMAP4.error(f"LOGIN failed for {PASSWORD}")
    with pytest.raises(MailError) as info:
        await reader().fetch_new(0)
    text = str(info.value) + "".join(traceback.format_exception(info.value))
    assert PASSWORD not in text
    assert FakeIMAP.instances[0].calls[-1] == ("logout",)


def test_password_not_in_repr():
    assert PASSWORD not in repr(reader())
    assert PASSWORD not in repr(InboundMail(uid=1, raw=PASSWORD.encode()))


def test_from_settings_needs_host_and_login():
    assert ImapReader.from_settings(Settings.from_env({})) is None
    env = {
        "DBR_IMAP_HOST": "mail.example.test",
        "DBR_SMTP_USERNAME": "removals@example.test",
        "DBR_SMTP_PASSWORD": PASSWORD,
    }
    r = ImapReader.from_settings(Settings.from_env(env))
    assert r is not None and r.port == 993 and r.username == "removals@example.test"
    assert ImapReader.from_settings(Settings.from_env({"DBR_IMAP_HOST": "x.test"})) is None


async def test_directory_mailbox_numbers_files_in_order():
    box = DirectoryMailbox(FIXTURES / "mail")
    first = await box.fetch_new(0)
    everything = first.mails
    names = sorted(p.name for p in (FIXTURES / "mail").glob("*.eml"))
    assert [m.uid for m in everything] == list(range(1, len(names) + 1))
    assert everything[0].raw == (FIXTURES / "mail" / names[0]).read_bytes()
    assert [m.uid for m in (await box.fetch_new(len(names) - 1)).mails] == [len(names)]
    again = await box.fetch_uids([2, 1, 999])
    assert [m.uid for m in again.mails] == [1, 2] and again.missing == {999}
    assert first.uidvalidity == again.uidvalidity == DirectoryMailbox.UIDVALIDITY


async def test_gmail_settings_read_over_implicit_tls_on_993():
    env = {
        "DBR_IMAP_HOST": "imap.gmail.com",
        "DBR_SMTP_USERNAME": "removals@example.test",
        "DBR_SMTP_PASSWORD": PASSWORD,
    }
    r = ImapReader.from_settings(Settings.from_env(env))
    assert r is not None and (r.host, r.port) == ("imap.gmail.com", 993)
    await r.fetch_new(0)
    (conn,) = FakeIMAP.instances
    assert ("select", "INBOX", True) in conn.calls
    assert conn.ssl_context.verify_mode is ssl.CERT_REQUIRED and conn.ssl_context.check_hostname
