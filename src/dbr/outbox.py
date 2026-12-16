"""The only way anything leaves this system.

The send gate is off by default. While it is off every action is held: nothing is
emailed, submitted or clicked. It has two keys, and it is on only while both are:

- the Azure switch, ``DBR_SENDING_ENABLED`` in the job's Terraform (a ceiling the owner
  raises with a reviewed apply; it stays ``"false"`` in this repo);
- the household's own switch, ``sending_requested`` in its settings file
  (``dbr.household_settings``), which the owner turns on from the web UI's Sending page
  after reading the letter previews, and may turn off there at any time.

``dbr.gate`` is the one place the two are combined. Every outward path asks its gate
before each action: the outbox, and the inbox's confirmation links
(``dbr.agents.inbox.LinkOpener``). The CLI passes a ``dbr.gate.LiveGate``, which reads
the settings file again (at most a few seconds old), so the owner turning their switch
off holds the rest of a running cycle. Even with the gate on an action goes out only
through a configured transport for its channel.

An email goes out only after the request ledger (``dbr.ledger``) has reserved it, in this
order: gate, channel and transport checks, ``ledger.reserve``, a second look at the gate,
the ``outbox_reserved`` evidence line, the transport, ``ledger.finish``, the ``outbox``
line. The reservation is written before the transport is called, so a crash leaves a
message that is never sent again. Server error text never reaches a reason or a line.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from dbr.evidence import EvidenceLog
from dbr.gate import FixedGate, Gate
from dbr.ledger import (
    DEFAULT_RESPONSE_DAYS,
    Ledger,
    LedgerError,
    RefusalReason,
    Reservation,
    SendOutcome,
)
from dbr.locks import LockHeld
from dbr.mail import MailboxUnavailable, NotSent
from dbr.models import ActionStatus, Channel, RemovalAction, utcnow


class EmailTransport(Protocol):
    async def send(self, *, to: str, subject: str, body: str, reply_to: str | None) -> str:
        """Send one message; return an opaque id for it (never an address or domain).

        Raise ``dbr.mail.NotSent`` when the server refused it, ``MailboxUnavailable``
        when it could not be reached, anything else when it may have gone."""
        ...


class RecordingTransport:
    """Test double: records what would have been sent."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str | None]] = []

    async def send(self, *, to: str, subject: str, body: str, reply_to: str | None) -> str:
        self.sent.append({"to": to, "subject": subject, "body": body, "reply_to": reply_to})
        return f"rec-{len(self.sent)}"


class Outbox:
    """Dispatches actions. ``gate`` is asked before each action (both keys, read again:
    ``dbr.gate.LiveGate``); ``sending_enabled`` is a fixed gate, for tests."""

    def __init__(
        self,
        *,
        evidence: EvidenceLog,
        gate: Gate | None = None,
        sending_enabled: bool | None = None,
        email: EmailTransport | None = None,
        reply_to: str | None = None,
        ledger: Ledger | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        if (gate is None) == (sending_enabled is None):
            raise ValueError("give the outbox a gate or sending_enabled, not both")
        self.gate: Gate = gate if gate is not None else FixedGate(bool(sending_enabled))
        self.evidence = evidence
        self.email = email
        self.reply_to = reply_to
        self.ledger = ledger
        self.clock = clock
        # Whether the gate was on at the last action the outbox looked at (or now, when
        # there was none): what the cycle report says.
        self.last_on: bool | None = None
        # True once the mailbox could not be reached: the pass should end.
        self.unavailable = False
        # True once an evidence line could not be written (a full disk): the pass should
        # end and exit non-zero. dispatch never raises for it.
        self.evidence_failed = False

    @property
    def sending_enabled(self) -> bool:
        if self.last_on is None:
            return self.gate.on()
        return self.last_on

    async def dispatch(
        self, action: RemovalAction, *, response_days: int = DEFAULT_RESPONSE_DAYS
    ) -> RemovalAction:
        result, extra = await self._dispatch(action, response_days)
        if extra.pop("duplicate", False):
            self._write("outbox_duplicate", **self._ids(result))
            return result
        if extra.pop("silent", False):
            return result
        self._write(
            "outbox",
            **self._ids(result),
            status=str(result.status),
            status_reason=result.status_reason,
            **extra,
        )
        return result

    def _write(self, step: str, **fields: object) -> None:
        """Evidence is best effort here: the action's true status is never hidden by a
        line that cannot be written."""
        try:
            self.evidence.write(step, **fields)
        except OSError:
            self.evidence_failed = True

    @staticmethod
    def _ids(a: RemovalAction) -> dict[str, str | None]:
        return {
            "person_id": a.person_id,
            "broker_id": a.broker_id,
            "listing_key": a.listing_key,
            "channel": str(a.channel),
            "letter": str(a.letter),
            "legal_basis": str(a.legal_basis),
            "law_state": str(a.law_state) if a.law_state else None,
        }

    async def _dispatch(
        self, action: RemovalAction, response_days: int
    ) -> tuple[RemovalAction, dict]:
        if action.status is not ActionStatus.HELD:
            return action, {}
        # Read again before each action, so a switch turned off mid-cycle holds the rest.
        self.last_on = self.gate.on()
        if not self.last_on:
            return action.model_copy(update={"status_reason": "sending is off"}), {}
        if action.channel is Channel.EMAIL:
            if self.email is None or not action.to:
                return action.model_copy(update={"status_reason": "no email transport"}), {}
            if self.ledger is None:
                return action.model_copy(update={"status_reason": "no request ledger"}), {}
            return await self._send_email(action, response_days)
        if action.channel is Channel.WEB_FORM:
            return action.model_copy(update={"status_reason": "browser worker not built yet"}), {}
        return action.model_copy(
            update={"status": ActionStatus.SKIPPED, "status_reason": "no channel"}
        ), {}

    def _held(self, action: RemovalAction, reason: str) -> RemovalAction:
        return action.model_copy(update={"status_reason": reason})

    async def _send_email(
        self, action: RemovalAction, response_days: int
    ) -> tuple[RemovalAction, dict]:
        assert self.ledger is not None and self.email is not None and action.to  # noqa: S101
        ledger = self.ledger
        try:
            reserved = ledger.reserve(action, self.clock(), response_days=response_days)
        except LedgerError:
            return self._held(action, "request ledger unreadable"), {}
        except LockHeld:
            return self._held(action, "request ledger busy"), {}
        except OSError:
            return self._held(action, "request ledger unavailable"), {}
        if not isinstance(reserved, Reservation):
            if reserved.reason is RefusalReason.DAILY_LIMIT:
                return self._held(action, "daily limit reached"), {"silent": True}
            return (
                action.model_copy(
                    update={"status": ActionStatus.SKIPPED, "status_reason": "already requested"}
                ),
                {"duplicate": True},
            )
        # Asked once more: the owner may have turned sending off while the ledger was busy.
        # Before the reserved line is written, so a released try leaves no trace to rebuild.
        self.last_on = self.gate.on()
        if not self.last_on:
            self._release(ledger, reserved)
            return self._held(action, "sending is off"), {}
        try:
            self.evidence.write(
                "outbox_reserved",
                **self._ids(action),
                response_days=response_days,
            )
        except Exception:  # noqa: BLE001 - no line, no send
            self.evidence_failed = True
            self._release(ledger, reserved)
            return self._held(action, "evidence line not written"), {}
        try:
            msg_id = await self.email.send(
                to=action.to,
                subject=action.subject,
                body=action.body,
                reply_to=self.reply_to,
            )
        except MailboxUnavailable:
            self.unavailable = True
            outcome = "released" if self._release(ledger, reserved) else "uncertain"
            return self._held(action, "mailbox unavailable"), {"outcome": outcome}
        except NotSent:
            self._finish(ledger, reserved, SendOutcome.NOT_SENT)
            failed = action.model_copy(
                update={"status": ActionStatus.FAILED, "status_reason": "refused by the server"}
            )
            return failed, {"outcome": "not_sent"}
        except Exception:  # noqa: BLE001 - it may have gone; never sent again
            self._finish(ledger, reserved, SendOutcome.UNCERTAIN)
            failed = action.model_copy(
                update={
                    "status": ActionStatus.FAILED,
                    "status_reason": "uncertain: not sent again",
                }
            )
            return failed, {"outcome": "uncertain"}
        # It went. A failed finish leaves the message `sending`, which recovery turns
        # `uncertain`: never reported as not sent.
        self._finish(ledger, reserved, SendOutcome.SENT)
        sent = action.model_copy(
            update={"status": ActionStatus.SENT, "status_reason": f"message {msg_id}"}
        )
        return sent, {"outcome": "sent"}

    def _release(self, ledger: Ledger, reserved: Reservation) -> bool:
        try:
            ledger.release(reserved)
        except Exception:  # noqa: BLE001 - left `sending`: recovery makes it uncertain
            return False
        return True

    def _finish(self, ledger: Ledger, reserved: Reservation, outcome: SendOutcome) -> None:
        # A failure leaves the message `sending`: recovery makes it uncertain.
        with contextlib.suppress(Exception):
            ledger.finish(reserved, outcome, self.clock())
