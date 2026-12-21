"""The household's dedicated alias mailbox: SMTP out (through the Outbox's send gate)
and IMAP in (read-only, for the Inbox agent).

Errors from either side are raised as ``MailError`` with the exception type only, never
the server's text, which can echo a login or a password.
"""


class MailError(Exception):
    """A mail server step failed. The message names the step and the error type only."""


class SendingLimit(MailError):
    """The mail provider refused to send now (a temporary 4xx answer, or one that speaks
    of a limit): it says nothing about the broker's address. The Outbox stops the rest of
    the batch for the day. The message is fixed: never the server's text."""


def has_line_break(value: str) -> bool:
    return "\r" in value or "\n" in value


__all__ = ["MailError", "SendingLimit", "has_line_break"]
