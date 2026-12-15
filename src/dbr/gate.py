"""The two keys of the send gate, combined in one place.

Sending (and opening a broker's confirmation link) is on only while both keys are on:

- the Azure switch, ``DBR_SENDING_ENABLED`` in the jobs' Terraform: a ceiling, raised
  only by the owner with a reviewed apply (it stays ``"false"`` in this repo);
- the household's own switch, ``sending_requested`` in its settings file
  (``dbr.household_settings``), turned on from the web UI's Sending page after the owner
  reads the letter previews, and off there at any time.

The CLI builds the gate once per run and hands ``SendGate.on`` to the outbox
(``dbr.outbox``) and the inbox's ``LinkOpener``. The web UI reads it to show the state;
this module holds no sending code, so the web UI may import it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from dbr.household_settings import HouseholdSettings, SettingsError, load_settings


@dataclass(frozen=True)
class SendGate:
    """The two keys of the send gate. ``household`` is False when the settings file is
    missing that choice, could not be read, or holds a broken owner choice (a note)."""

    azure: bool
    household: bool
    # Why the household's key reads off when that is not the owner's own choice, or None.
    household_problem: str | None = None

    @property
    def on(self) -> bool:
        return self.azure and self.household

    @property
    def label(self) -> str:
        """The status line: both keys, in plain words."""
        if self.on:
            return "on"
        reasons = []
        if not self.azure:
            reasons.append("Azure switch off")
        if self.household_problem is not None:
            reasons.append(f"your switch off: {self.household_problem}")
        elif not self.household:
            reasons.append("your switch off")
        return f"off ({'; '.join(reasons)})"


def send_gate(
    azure: bool, stored: HouseholdSettings | None, problem: str | None = None
) -> SendGate:
    """The gate from the Azure switch and the household's settings (None when they could
    not be read; ``problem`` says why, in a few words with no value)."""
    if stored is None:
        return SendGate(azure, False, problem or "settings file not readable")
    if stored.notes:
        return SendGate(azure, False, "a choice in the settings file is not valid")
    return SendGate(azure, stored.sending_requested)


def load_gate(
    azure: bool, data_dir: Path, household_id: str
) -> tuple[SendGate, HouseholdSettings | None]:
    """The gate and the household's settings (None when the file cannot be read or is not
    valid: then the household's key reads off). Never raises, so a broken settings file
    holds sending and stops nothing else. The CLI and the web UI both read it here."""
    try:
        stored = load_settings(data_dir, household_id)
    except SettingsError:
        return send_gate(azure, None, "settings file not valid"), None
    except OSError:
        return send_gate(azure, None, "settings file not readable"), None
    return send_gate(azure, stored), stored
