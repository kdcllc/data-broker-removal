import pytest

from dbr.config import Settings

MAIL_ENV = {
    "DBR_SMTP_HOST": "mail.example.test",
    "DBR_SMTP_USERNAME": "removals@example.test",
    "DBR_SMTP_PASSWORD": "smtp-secret-test",
    "DBR_IMAP_HOST": "mail.example.test",
}


def test_mail_settings_default_ports_and_imap_falls_back_to_smtp_login():
    s = Settings.from_env(MAIL_ENV)
    assert s.smtp_port == 587 and s.imap_port == 993
    assert s.imap_username == "removals@example.test"
    assert s.imap_password == "smtp-secret-test"


def test_imap_login_can_differ_from_smtp():
    s = Settings.from_env(
        {**MAIL_ENV, "DBR_IMAP_USERNAME": "reader@example.test", "DBR_IMAP_PASSWORD": "imap-x"}
    )
    assert s.imap_username == "reader@example.test" and s.imap_password == "imap-x"


def test_ports_are_read_and_checked():
    s = Settings.from_env({**MAIL_ENV, "DBR_SMTP_PORT": "465", "DBR_IMAP_PORT": "1993"})
    assert s.smtp_port == 465 and s.imap_port == 1993
    with pytest.raises(ValueError, match="DBR_SMTP_PORT"):
        Settings.from_env({"DBR_SMTP_PORT": "abc"})
    with pytest.raises(ValueError, match="DBR_IMAP_PORT"):
        Settings.from_env({"DBR_IMAP_PORT": "70000"})


def test_passwords_never_in_repr_or_str():
    s = Settings.from_env({**MAIL_ENV, "DBR_IMAP_PASSWORD": "imap-secret-test"})
    for text in (repr(s), str(s)):
        assert "smtp-secret-test" not in text and "imap-secret-test" not in text
        assert "mail.example.test" in text  # the rest is still shown


def test_no_mail_settings_by_default():
    s = Settings.from_env({})
    assert s.smtp_host is None and s.imap_host is None and s.imap_password is None


def test_authserv_id_is_read_and_normalised():
    assert Settings.from_env({}).imap_authserv_id is None
    s = Settings.from_env({"DBR_IMAP_AUTHSERV_ID": "  Mail.Example.TEST. "})
    assert s.imap_authserv_id == "mail.example.test"


@pytest.mark.parametrize("bad", ["mail.example.test; dmarc=pass", "two words", "a\nb", "-x.test"])
def test_a_malformed_authserv_id_is_refused_without_echoing_it(bad):
    with pytest.raises(ValueError, match="DBR_IMAP_AUTHSERV_ID") as info:
        Settings.from_env({"DBR_IMAP_AUTHSERV_ID": bad})
    assert bad not in str(info.value)


@pytest.mark.parametrize("bad", ["+465", "４６５", "٤٦٥", "4_65", "0", "65536", "123456"])
def test_ports_take_ascii_digits_only(bad):
    with pytest.raises(ValueError, match="DBR_SMTP_PORT"):
        Settings.from_env({"DBR_SMTP_PORT": bad})
    with pytest.raises(ValueError, match="DBR_IMAP_PORT"):
        Settings.from_env({"DBR_IMAP_PORT": bad})


@pytest.mark.parametrize("good", ["1", "465", " 993 ", "65535", "00025"])
def test_plain_ascii_ports_are_read(good):
    assert Settings.from_env({"DBR_SMTP_PORT": good}).smtp_port == int(good)


def test_usernames_never_in_repr_or_str():
    s = Settings.from_env({**MAIL_ENV, "DBR_IMAP_USERNAME": "reader-x@example.test"})
    assert s.smtp_username == "removals@example.test"
    for text in (repr(s), str(s)):
        assert "removals@example.test" not in text and "reader-x@example.test" not in text


def test_gmail_settings_need_only_host_address_and_app_password():
    """A new Gmail mailbox: smtp.gmail.com STARTTLS on 587, imap.gmail.com TLS on 993,
    one app password for both. The defaults already fit, so no port has to be set."""
    s = Settings.from_env(
        {
            "DBR_SMTP_HOST": "smtp.gmail.com",
            "DBR_SMTP_USERNAME": "removals@example.test",
            "DBR_SMTP_PASSWORD": "app-password-test",
            "DBR_IMAP_HOST": "imap.gmail.com",
            "DBR_IMAP_AUTHSERV_ID": "mx.google.com",
        }
    )
    assert (s.smtp_host, s.smtp_port) == ("smtp.gmail.com", 587)
    assert (s.imap_host, s.imap_port) == ("imap.gmail.com", 993)
    assert s.imap_username == "removals@example.test"
    assert s.imap_password == "app-password-test"
    assert s.imap_authserv_id == "mx.google.com"
