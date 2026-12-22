from __future__ import annotations

from pathlib import Path

import pytest

from dbr.catalog import load_catalog
from dbr.models import Broker, Household
from dbr.profiles import load_household

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
EXAMPLE = ROOT / "examples" / "household.example.yaml"
NAMES = ["Avery", "Jordan", "Riley", "Springfield", "555-0100", "avery@example.test"]


@pytest.fixture
def household() -> Household:
    return load_household(EXAMPLE)


@pytest.fixture
def brokers() -> list[Broker]:
    return load_catalog(FIXTURES / "catalog.yaml")


def household_switch_on(
    data_dir: Path,
    household_id: str = "example-family",
    *,
    catalog: Path | None = None,
    household_file: Path = EXAMPLE,
) -> None:
    """Turn the household's key of the send gate on in its settings file (the Azure key is
    DBR_SENDING_ENABLED), for the letters of ``household_file`` and ``catalog`` (None:
    the bundled catalog), as the Sending page does. Both keys must be on, and the letters
    unchanged since, for anything to go out."""
    from datetime import UTC, datetime

    from dbr.gate import fingerprint_for
    from dbr.household_settings import update_settings

    at = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    household = load_household(household_file)
    brokers = load_catalog(catalog)
    update_settings(
        data_dir,
        household_id,
        lambda s: s.model_copy(
            update={
                "sending_requested": True,
                "sending_requested_at": at,
                "sending_requested_by": "owner",
                "sending_fingerprint": fingerprint_for(household, brokers, s),
            }
        ),
        now=at,
    )


@pytest.fixture(autouse=True)
def no_microsoft_sign_in(monkeypatch):
    """No test reaches Microsoft: building an msal application (which fetches the
    authority's metadata) fails unless a test passes its own fake factory."""

    def refuse(client_id: str):
        raise AssertionError("a test tried to build a real msal application")

    monkeypatch.setattr("dbr.mail.oauth.public_app", refuse)


@pytest.fixture(autouse=True)
def no_tavily(monkeypatch):
    """No test reaches Tavily or sees a search key: the search environment is unset and
    the search client's one network call raises."""
    for name in ("DBR_TAVILY_API_KEY", "DBR_SEARCH_ENABLED", "DBR_APP_VAULT_URI"):
        monkeypatch.delenv(name, raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to reach Tavily")

    monkeypatch.setattr("dbr.search.tavily.urlopen", refuse)
