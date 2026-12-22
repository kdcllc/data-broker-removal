"""The two-key search gate: DBR_SEARCH_ENABLED and the household's search_requested."""

from __future__ import annotations

import pytest

from dbr.gate import LiveSearchGate, SearchGate, search_gate, send_gate
from dbr.household_settings import HouseholdSettings, dump_settings, settings_path

HID = "example-family"
COMBOS = [(False, False), (False, True), (True, False), (True, True)]


def _write(tmp_path, requested: bool) -> None:
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_settings(HouseholdSettings(household_id=HID, search_requested=requested)))


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.mark.parametrize(("azure", "household"), COMBOS)
def test_only_both_keys_open_search(azure, household):
    gate = search_gate(azure, HouseholdSettings(household_id=HID, search_requested=household))
    assert isinstance(gate, SearchGate)
    assert gate.on is (azure and household)
    assert (gate.label == "on") is (azure and household)


def test_labels_name_the_key():
    assert (
        "Azure switch off"
        in search_gate(False, HouseholdSettings(household_id=HID, search_requested=True)).label
    )
    assert "household switch off" in search_gate(True, HouseholdSettings(household_id=HID)).label
    assert "no settings file" in search_gate(True, None).label
    assert search_gate(True, None, "settings file not valid").on is False


def _live(tmp_path, azure, env, clock):
    return LiveSearchGate(
        azure=azure, data_dir=tmp_path, household_id=HID, clock=clock, environ=lambda: env[0]
    )


@pytest.mark.parametrize(("azure", "household"), COMBOS)
def test_live_gate_is_a_property_and_closed_unless_both(tmp_path, azure, household):
    _write(tmp_path, household)
    gate = _live(tmp_path, azure, ["true"], Clock())
    assert bool(gate.on) is (azure and household)


def test_live_gate_turns_off_within_max_age(tmp_path):
    _write(tmp_path, True)
    clock, env = Clock(), ["true"]
    gate = _live(tmp_path, True, env, clock)
    assert gate.on is True
    _write(tmp_path, False)
    assert gate.on is True  # kept reading
    clock.t = 2.5
    assert gate.on is False
    _write(tmp_path, True)
    clock.t = 5.0
    assert gate.on is True
    env[0] = "false"
    clock.t = 8.0
    assert gate.on is False


def test_environment_never_raises_azure(tmp_path):
    _write(tmp_path, True)
    gate = _live(tmp_path, False, ["true"], Clock())
    assert gate.on is False


def test_missing_or_corrupt_settings_keep_search_off(tmp_path):
    clock = Clock()
    gate = _live(tmp_path, True, ["true"], clock)
    assert gate.on is False
    path = settings_path(tmp_path, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("search_requested: [unclosed")
    clock.t = 5.0
    assert gate.on is False
    assert "no settings" not in gate.current().label


def test_keys_stay_separate():
    send_only = HouseholdSettings(
        household_id=HID, sending_requested=True, sending_fingerprint="0123456789abcdef"
    )
    assert search_gate(True, send_only).on is False
    search_only = HouseholdSettings(household_id=HID, search_requested=True)
    assert send_gate(True, search_only, fingerprint="0123456789abcdef").on is False
