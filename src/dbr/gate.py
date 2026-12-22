"""The two keys of the send gate, combined in one place.

Sending (and opening a broker's confirmation link) is on only while both keys are on:

- the Azure switch, ``DBR_SENDING_ENABLED`` in the jobs' Terraform: a ceiling, raised
  only by the owner with a reviewed apply (it stays ``"false"`` in this repo);
- the household's own switch, ``sending_requested`` in its settings file
  (``dbr.household_settings``), turned on from the web UI's Sending page after the owner
  reads the letter previews, and off there at any time.

The household's switch counts as on only for the letters the owner read: turning it on
stores the letters' fingerprint (``sending_fingerprint``, ``dbr.preview``), and while
the fingerprint of the letters now (household file, catalog, broker choices, wording)
differs from it, sending is held with "letters changed since you turned sending on".

A run reads the gate again before each send and each confirmation link (``LiveGate``),
so turning the household's switch off (or the Azure switch, in the environment) holds
the rest of a running cycle within ``LiveGate.max_age`` seconds. The fingerprint a live
gate compares with is the one of the letters that run composes, fixed at its start.

The web UI reads the gate to show the state; this module holds no sending code, so the
web UI may import it.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from dbr.config import search_flag, sending_flag
from dbr.household_settings import (
    HouseholdSettings,
    SettingsError,
    default_off_ids,
    load_settings,
)
from dbr.letters import LetterWording
from dbr.models import Broker, Household
from dbr.preview import letters_fingerprint

LETTERS_CHANGED = "letters changed since you turned sending on; read the new previews"


class Gate(Protocol):
    """What the outbox and the link opener ask before each outward action."""

    def on(self) -> bool: ...


@dataclass(frozen=True)
class SendGate:
    """The two keys of the send gate. ``household`` is False when the settings file is
    missing that choice, could not be read, holds a broken owner choice (a note), or
    when the letters changed since the owner turned it on (``letters_changed``)."""

    azure: bool
    household: bool
    # Why the household's key reads off when that is not the owner's own choice, or None.
    household_problem: str | None = None
    # The owner's switch is on, but for letters that have changed since.
    letters_changed: bool = False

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
        if self.letters_changed:
            reasons.append(LETTERS_CHANGED)
        elif self.household_problem is not None:
            reasons.append(f"your switch off: {self.household_problem}")
        elif not self.household:
            reasons.append("your switch off")
        return f"off ({'; '.join(reasons)})"


def send_gate(
    azure: bool,
    stored: HouseholdSettings | None,
    problem: str | None = None,
    *,
    fingerprint: str | None = None,
) -> SendGate:
    """The gate from the Azure switch and the household's settings (None when they could
    not be read; ``problem`` says why, in a few words with no value). ``fingerprint`` is
    the letters' fingerprint now (``fingerprint_for``); the household's switch counts
    only while it equals the one stored when the switch was turned on."""
    if stored is None:
        return SendGate(azure, False, problem or "settings file not readable")
    if stored.notes:
        return SendGate(azure, False, "a choice in the settings file is not valid")
    if not stored.sending_requested:
        return SendGate(azure, False)
    if fingerprint is None or stored.sending_fingerprint != fingerprint:
        return SendGate(azure, False, letters_changed=True)
    return SendGate(azure, True)


def fingerprint_for(
    household: Household, brokers: list[Broker], stored: HouseholdSettings | None
) -> str:
    """The fingerprint of the letters a run composes with ``stored``'s broker choices and
    wording (the defaults when None)."""
    off = stored.brokers_off(brokers) if stored else default_off_ids(brokers)
    wording = stored.wording if stored else LetterWording()
    return letters_fingerprint(household, brokers, off, wording)


def read_settings(data_dir: Path, household_id: str) -> tuple[HouseholdSettings | None, str | None]:
    """The settings, or None and why (a few words, no value). Never raises."""
    try:
        return load_settings(data_dir, household_id), None
    except SettingsError:
        return None, "settings file not valid"
    except OSError:
        return None, "settings file not readable"


def load_gate(
    azure: bool, data_dir: Path, household: Household, brokers: list[Broker]
) -> tuple[SendGate, HouseholdSettings | None]:
    """The gate and the household's settings (None when the file cannot be read or is not
    valid: then the household's key reads off). Never raises, so a broken settings file
    holds sending and stops nothing else. The CLI and the web UI both read it here."""
    stored, problem = read_settings(data_dir, household.id)
    if stored is None:
        return send_gate(azure, None, problem), None
    fingerprint = fingerprint_for(household, brokers, stored)
    return send_gate(azure, stored, fingerprint=fingerprint), stored


class FixedGate:
    """A gate that does not change (tests, and callers that decided once)."""

    def __init__(self, on: bool) -> None:
        self._on = on

    def on(self) -> bool:
        return self._on


class LiveGate:
    """The gate read again before each outward action: the settings file, and the Azure
    switch in the environment (which can only lower ``azure``, the value the run started
    with). ``fingerprint`` is that of the letters this run composes, fixed at its start.
    A reading is kept for at most ``max_age`` seconds."""

    def __init__(
        self,
        *,
        azure: bool,
        data_dir: Path,
        household_id: str,
        fingerprint: str,
        max_age: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        environ: Callable[[], str | None] = lambda: os.environ.get("DBR_SENDING_ENABLED"),
    ) -> None:
        self.azure = azure
        self.data_dir = data_dir
        self.household_id = household_id
        self.fingerprint = fingerprint
        self.max_age = max_age
        self._clock = clock
        self._environ = environ
        self._read: tuple[float, SendGate] | None = None

    def current(self) -> SendGate:
        at = self._clock()
        if self._read is not None and at - self._read[0] < self.max_age:
            return self._read[1]
        azure = self.azure and sending_flag(self._environ())
        stored, problem = read_settings(self.data_dir, self.household_id)
        gate = send_gate(azure, stored, problem, fingerprint=self.fingerprint)
        self._read = (at, gate)
        return gate

    def on(self) -> bool:
        return self.current().on


@dataclass(frozen=True)
class SearchGate:
    """The two keys of listing search: the Azure switch (``DBR_SEARCH_ENABLED``) and the
    household's ``search_requested``. No fingerprint is involved. Kept apart from the
    send gate: a search key never opens sending, a send key never opens search."""

    azure: bool
    household: bool
    # Why the household's key reads off when that is not the owner's own choice, or None.
    household_problem: str | None = None

    @property
    def on(self) -> bool:
        return self.azure and self.household

    @property
    def label(self) -> str:
        """Which key holds search, in a few words with no value."""
        if self.on:
            return "on"
        reasons = []
        if not self.azure:
            reasons.append("Azure switch off")
        if self.household_problem is not None:
            reasons.append(self.household_problem)
        elif not self.household:
            reasons.append("household switch off")
        return f"off ({'; '.join(reasons)})"


def search_gate(
    azure: bool, stored: HouseholdSettings | None, problem: str | None = None
) -> SearchGate:
    """The search gate from the Azure switch and the household's settings (None when they
    could not be read; ``problem`` says why, in a few words with no value)."""
    if stored is None:
        return SearchGate(azure, False, problem or "no settings file")
    return SearchGate(azure, bool(stored.search_requested))


class LiveSearchGate:
    """The search gate read again before each search: the settings file, and the Azure
    switch in the environment (which can only lower ``azure``). A reading is kept for at
    most ``max_age`` seconds. ``on`` is a property (this is not a ``Gate``)."""

    def __init__(
        self,
        *,
        azure: bool,
        data_dir: Path,
        household_id: str,
        max_age: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        environ: Callable[[], str | None] = lambda: os.environ.get("DBR_SEARCH_ENABLED"),
    ) -> None:
        self.azure = azure
        self.data_dir = data_dir
        self.household_id = household_id
        self.max_age = max_age
        self._clock = clock
        self._environ = environ
        self._read: tuple[float, SearchGate] | None = None

    def current(self) -> SearchGate:
        at = self._clock()
        if self._read is not None and at - self._read[0] < self.max_age:
            return self._read[1]
        azure = self.azure and search_flag(self._environ())
        stored, problem = read_settings(self.data_dir, self.household_id)
        gate = search_gate(azure, stored, problem)
        self._read = (at, gate)
        return gate

    @property
    def on(self) -> bool:
        return self.current().on
