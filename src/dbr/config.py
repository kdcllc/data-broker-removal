"""Settings, read from the environment. Real values never live in the repo."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    household_file: Path | None
    sending_enabled: bool
    azure_openai_endpoint: str | None
    azure_openai_deployment: str | None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        default_dir = Path.home() / ".local" / "share" / "dbr"
        household = e.get("DBR_HOUSEHOLD_FILE")
        return cls(
            data_dir=Path(e.get("DBR_DATA_DIR") or default_dir),
            household_file=Path(household) if household else None,
            # Off unless set on purpose. Nothing leaves while this is off.
            sending_enabled=_flag(e.get("DBR_SENDING_ENABLED")),
            azure_openai_endpoint=e.get("AZURE_OPENAI_ENDPOINT") or None,
            azure_openai_deployment=e.get("AZURE_OPENAI_DEPLOYMENT") or None,
        )
