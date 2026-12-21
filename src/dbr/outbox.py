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

Registry letters mean hundreds of emails, so with the gate on an email is also checked,
in this order, against the household's own evidence log (read once per run, then kept up
to date as the run sends):

- **No repeats.** While a request to a broker for a person was sent less than
  ``RESEND_DAYS`` (45) days ago, no request to that broker for that person is sent
  (``skipped``, "already sent within 45 days"), whatever its listing: brokers have 45
  days to answer, and a cycle that runs daily to work off a backlog never writes to a
  broker twice. A second listing of the same person at the same broker waits for the
  first cycle after that.
- **The daily limit.** At most ``daily_limit`` emails (``DBR_DAILY_SEND_LIMIT``, default
  100) go per household per UTC day, counted from the log's ``sent`` lines. The rest are
  ``deferred``: held back, recorded in the log as their own status (ids only), and sent by
  a later day's cycle (``dbr scheduled`` runs one while a backlog remains).
- **The provider's limit.** A refusal the transport reports as the mail provider's
  sending limit (``dbr.mail.SendingLimit``: an SMTP 4xx, or a refusal that speaks of a
  limit; ported from f-ck_data_brokers) stops the batch for the rest of the UTC day: that
  email and every one after it are ``deferred``, and a later run on the same day defers
  too. After ``MAX_FAILURES_IN_A_ROW`` other transport failures in a row the rest of the
  batch is deferred as well, so a broken mail server is not tried hundreds of times.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from dbr.evidence import EvidenceLog
from dbr.gate import FixedGate, Gate
from dbr.mail import SendingLimit
from dbr.models import ActionStatus, Channel, RemovalAction, utcnow

# A request sent to a broker for a person is not sent again for this many days.
RESEND_DAYS = 45
DEFAULT_DAILY_SEND_LIMIT = 100
MAX_FAILURES_IN_A_ROW = 3
ALREADY_SENT = f"already sent within {RESEND_DAYS} days"
DAILY_LIMIT = "held back: the daily send limit is reached; a later day sends it"
PROVIDER_LIMIT = "held back: the mail provider's sending limit; a later day sends it"
FAILING = "held back: sending kept failing; a later day sends it"


def _at(line: dict[str, Any]) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(line.get("at") or ""))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


class SendHistory:
    """What the household's evidence log says about earlier sends: the latest send per
    (broker, person), the emails sent per UTC day, and the days the provider's limit was
    hit. Ids, times and statuses only."""

    def __init__(self, lines: list[dict[str, Any]]) -> None:
        self.last_sent: dict[tuple[str, str], datetime] = {}
        self.sent_on: dict[str, int] = {}
        self.provider_limit_on: set[str] = set()
        for line in lines:
            if line.get("step") != "outbox":
                continue
            at = _at(line)
            if at is None:
                continue
            if line.get("status") == str(ActionStatus.SENT):
                self.record_sent(str(line.get("broker_id")), str(line.get("person_id")), at)
            elif line.get("status_reason") == PROVIDER_LIMIT:
                self.provider_limit_on.add(_day(at))

    def record_sent(self, broker_id: str, person_id: str, at: datetime) -> None:
        key = (broker_id, person_id)
        if key not in self.last_sent or at > self.last_sent[key]:
            self.last_sent[key] = at
        self.sent_on[_day(at)] = self.sent_on.get(_day(at), 0) + 1

    def sent_recently(self, broker_id: str, person_id: str, now: datetime) -> bool:
        at = self.last_sent.get((broker_id, person_id))
        return at is not None and now - at < timedelta(days=RESEND_DAYS)


def _day(at: datetime) -> str:
    return at.astimezone(UTC).date().isoformat()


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
        daily_limit: int = DEFAULT_DAILY_SEND_LIMIT,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        if (gate is None) == (sending_enabled is None):
            raise ValueError("give the outbox a gate or sending_enabled, not both")
        if daily_limit < 0:
            raise ValueError("daily_limit must be zero or more")
        self.gate: Gate = gate if gate is not None else FixedGate(bool(sending_enabled))
        self.evidence = evidence
        self.email = email
        self.reply_to = reply_to
        self.daily_limit = daily_limit
        self._clock = clock
        self._history: SendHistory | None = None
        self._failures_in_a_row = 0
        self._stopped: str | None = None  # why the rest of this batch is held back
        # Emails held back by a limit in this run: a backlog for a later day.
        self.deferred = 0
        # Whether the gate was on at the last action the outbox looked at (or now, when
        # there was none): what the cycle report says.
        self.last_on: bool | None = None

    @property
    def sending_enabled(self) -> bool:
        if self.last_on is None:
            return self.gate.on()
        return self.last_on

    def history(self) -> SendHistory:
        """The household's earlier sends, read from the evidence log once per run."""
        if self._history is None:
            self._history = SendHistory(self.evidence.read())
        return self._history

    async def dispatch(self, action: RemovalAction) -> RemovalAction:
        result = await self._dispatch(action)
        if result.status is ActionStatus.DEFERRED:
            self.deferred += 1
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
            return await self._send_email(action)
        if action.channel is Channel.WEB_FORM:
            return action.model_copy(update={"status_reason": "browser worker not built yet"})
        return action.model_copy(
            update={"status": ActionStatus.SKIPPED, "status_reason": "no channel"}
        )

    def _defer(self, action: RemovalAction, reason: str) -> RemovalAction:
        return action.model_copy(update={"status": ActionStatus.DEFERRED, "status_reason": reason})

    async def _send_email(self, action: RemovalAction) -> RemovalAction:
        """One email, after the repeat check and the limits (see the module docstring)."""
        assert self.email is not None and action.to
        now = self._clock()
        history = self.history()
        if history.sent_recently(action.broker_id, action.person_id, now):
            return action.model_copy(
                update={"status": ActionStatus.SKIPPED, "status_reason": ALREADY_SENT}
            )
        if self._stopped is not None:
            return self._defer(action, self._stopped)
        if _day(now) in history.provider_limit_on:
            self._stopped = PROVIDER_LIMIT
            return self._defer(action, PROVIDER_LIMIT)
        if history.sent_on.get(_day(now), 0) >= self.daily_limit:
            return self._defer(action, DAILY_LIMIT)
        try:
            msg_id = await self.email.send(
                to=action.to,
                subject=action.subject,
                body=action.body,
                reply_to=self.reply_to,
            )
        except SendingLimit:
            # The provider will take no more today: this one and the rest wait.
            self._stopped = PROVIDER_LIMIT
            history.provider_limit_on.add(_day(now))
            return self._defer(action, PROVIDER_LIMIT)
        except Exception as exc:  # noqa: BLE001 - transport errors are recorded, not raised
            self._failures_in_a_row += 1
            if self._failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                self._stopped = FAILING
            return action.model_copy(
                update={"status": ActionStatus.FAILED, "status_reason": type(exc).__name__}
            )
        self._failures_in_a_row = 0
        history.record_sent(action.broker_id, action.person_id, self._clock())
        return action.model_copy(
            update={"status": ActionStatus.SENT, "status_reason": f"message {msg_id}"}
        )
