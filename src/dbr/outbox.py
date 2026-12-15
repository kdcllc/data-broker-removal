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
"""

from __future__ import annotations

from typing import Protocol

from dbr.evidence import EvidenceLog
from dbr.gate import FixedGate, Gate
from dbr.models import ActionStatus, Channel, RemovalAction


class EmailTransport(Protocol):
    async def send(self, *, to: str, subject: str, body: str, reply_to: str | None) -> str:
        """Send one message; return an opaque id for it (never an address or domain)."""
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
    ) -> None:
        if (gate is None) == (sending_enabled is None):
            raise ValueError("give the outbox a gate or sending_enabled, not both")
        self.gate: Gate = gate if gate is not None else FixedGate(bool(sending_enabled))
        self.evidence = evidence
        self.email = email
        self.reply_to = reply_to
        # Whether the gate was on at the last action the outbox looked at (or now, when
        # there was none): what the cycle report says.
        self.last_on: bool | None = None

    @property
    def sending_enabled(self) -> bool:
        if self.last_on is None:
            return self.gate.on()
        return self.last_on

    async def dispatch(self, action: RemovalAction) -> RemovalAction:
        result = await self._dispatch(action)
        self.evidence.write(
            "outbox",
            person_id=result.person_id,
            broker_id=result.broker_id,
            listing_key=result.listing_key,
            channel=str(result.channel),
            legal_basis=str(result.legal_basis),
            status=str(result.status),
            status_reason=result.status_reason,
        )
        return result

    async def _dispatch(self, action: RemovalAction) -> RemovalAction:
        if action.status is not ActionStatus.HELD:
            return action
        # Read again before each action, so a switch turned off mid-cycle holds the rest.
        self.last_on = self.gate.on()
        if not self.last_on:
            return action.model_copy(update={"status_reason": "sending is off"})
        if action.channel is Channel.EMAIL:
            if self.email is None or not action.to:
                return action.model_copy(update={"status_reason": "no email transport"})
            try:
                msg_id = await self.email.send(
                    to=action.to,
                    subject=action.subject,
                    body=action.body,
                    reply_to=self.reply_to,
                )
            except Exception as exc:  # noqa: BLE001 - transport errors are recorded, not raised
                return action.model_copy(
                    update={"status": ActionStatus.FAILED, "status_reason": type(exc).__name__}
                )
            return action.model_copy(
                update={"status": ActionStatus.SENT, "status_reason": f"message {msg_id}"}
            )
        if action.channel is Channel.WEB_FORM:
            return action.model_copy(update={"status_reason": "browser worker not built yet"})
        return action.model_copy(
            update={"status": ActionStatus.SKIPPED, "status_reason": "no channel"}
        )
