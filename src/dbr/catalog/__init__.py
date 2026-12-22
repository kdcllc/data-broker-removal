"""The broker catalog shipped with the package.

``brokers.yaml`` holds the seed brokers; ``us_registry.yaml`` holds the US brokers imported
from the public data-broker registries by ``scripts/import_brokers.py``. Entries hold public
facts only (name, domain, kind, known hurdles) and a contact channel taken from the broker's
own registry data: a role mailbox and an https page on its domain. An entry with no channel
is recorded and skipped, never guessed.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

import yaml

from dbr.models import Broker

BUNDLED_FILES = ("brokers.yaml", "us_registry.yaml")


def _read(text: str) -> list[Broker]:
    raw = yaml.safe_load(text) or {}
    return [Broker.model_validate(b) for b in raw.get("brokers", [])]


def _unique(label: str, values: list[str]) -> None:
    seen: set[str] = set()
    for v in values:
        if v in seen:
            raise ValueError(f"broker {label} must be unique: {v}")
        seen.add(v)


def load_catalog(path: Path | None = None) -> list[Broker]:
    """The bundled catalog (seeds, then imported) or, given a path, that file alone."""
    if path is None:
        brokers: list[Broker] = []
        for name in BUNDLED_FILES:
            brokers += _read(resources.files("dbr.catalog").joinpath(name).read_text("utf-8"))
    else:
        brokers = _read(path.read_text("utf-8"))
    _unique("ids", [b.id for b in brokers])
    _unique("domains", [b.domain for b in brokers])
    _unique("domains and aliases", [h for b in brokers for h in (b.domain, *b.aliases)])
    _unique("mailboxes", [b.privacy_email.lower() for b in brokers if b.privacy_email])
    return brokers
