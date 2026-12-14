"""Command line: run one removal cycle for a household.

    dbr run --household ~/.local/share/dbr/household.yaml --fixtures tests/fixtures/search

Output shows ids and counts, never names or contact details.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from pydantic import ValidationError

from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import FixtureSearcher, ScoutAgent
from dbr.catalog import load_catalog
from dbr.config import Settings
from dbr.evidence import EvidenceLog
from dbr.models import CycleRequest
from dbr.outbox import Outbox
from dbr.profiles import ProfileError, load_household
from dbr.workflow import build_workflow, clear_checkpoints, run_cycle


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dbr", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one removal cycle")
    run.add_argument("--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)")
    run.add_argument("--catalog", type=Path, help="broker catalog YAML (default: bundled)")
    run.add_argument(
        "--fixtures",
        type=Path,
        required=True,
        help="saved search results; the live browser worker is not built yet",
    )
    run.add_argument(
        "--data-dir", type=Path, help="evidence and checkpoints (default $DBR_DATA_DIR)"
    )
    return p


async def _run(args: argparse.Namespace, settings: Settings) -> int:
    household_file = args.household or settings.household_file
    if household_file is None:
        print("dbr: give --household or set DBR_HOUSEHOLD_FILE", file=sys.stderr)
        return 2
    try:
        household = load_household(household_file)
    except ValidationError as exc:
        # Never echo input values: they are personal data.
        for err in exc.errors():
            where = ".".join(str(x) for x in err["loc"])
            print(f"dbr: household file: {where}: {err['msg']}", file=sys.stderr)
        return 2
    except ProfileError as exc:
        print(f"dbr: {exc}", file=sys.stderr)
        return 2
    data_dir = args.data_dir or settings.data_dir
    evidence = EvidenceLog(data_dir, household.id)

    agent = None
    if settings.azure_openai_endpoint:
        try:
            from dbr.llm import build_match_agent

            agent = build_match_agent(settings)
        except ImportError as exc:
            print(
                f"dbr: model unavailable ({exc.name or 'missing package'}); "
                "using rules only. Install with: pip install -e '.[azure]'",
                file=sys.stderr,
            )

    workflow = build_workflow(
        scout=ScoutAgent(FixtureSearcher(args.fixtures)),
        matcher=MatchAgent(agent),
        requester=RequestAgent(),
        outbox=Outbox(
            sending_enabled=settings.sending_enabled,
            evidence=evidence,
            reply_to=household.contact_email,
        ),
        evidence=evidence,
        checkpoint_dir=data_dir / "checkpoints" / household.id,
    )
    checkpoints = data_dir / "checkpoints" / household.id
    report = await run_cycle(
        workflow, CycleRequest(household=household, brokers=load_catalog(args.catalog))
    )
    clear_checkpoints(checkpoints)
    print("\n".join(report.summary_lines()))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return asyncio.run(_run(args, Settings.from_env()))


if __name__ == "__main__":
    raise SystemExit(main())
