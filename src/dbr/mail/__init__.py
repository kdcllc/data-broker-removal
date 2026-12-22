"""The household's dedicated alias mailbox: SMTP out (through the Outbox's send gate)
and IMAP in (read-only, for the Inbox agent).

Errors from either side are raised as ``MailError`` with the exception type only, never
the server's text, which can echo a login or a password.
"""


class MailError(Exception):
    """A mail server step failed. The message names the step and the error type only."""


class NotSent(MailError):
    """The server refused the sender, the recipient or the data: the message did not go."""


class MailboxUnavailable(NotSent):  # noqa: N818 - the state, not an error kind
    """No connection, TLS or login failure: nothing of this message reached the server.
    It says nothing about the message itself."""


def has_line_break(value: str) -> bool:
    return "\r" in value or "\n" in value


__all__ = ["MailError", "MailboxUnavailable", "NotSent", "has_line_break"]
