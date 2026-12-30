"""Record the evaluation fixtures. Live mode spends real money.

uv run --env-file .env python evals/record.py --yes        # record what is missing
uv run python evals/record.py --dry-run --only <name>      # scripted model, temporary directory

Both need the compose ClickHouse. A fixture is a replay bundle plus truth.json, expected.json and
meta.json. Existing fixtures are kept unless --overwrite is given.
"""

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from harness import FIXTURES, write_json
from scoring import is_correct
from triage_domain import AlertEvent
from triage_reasoning import bundle, tracing
from triage_reasoning.graph import InvestigationResult, Settings
from triage_reasoning.llm import (
    PRICES,
    LiteLLMClient,
    ModelClient,
    ModelRequest,
    ModelResponse,
)
from triage_snapshots import SnapshotStore
from triage_tools.gateway import RecordingGateway, ToolGateway
from triage_world.archetypes import Archetype
from triage_world.scenario import GroundTruth, Scenario, generate

TOTAL = 30
FIRST_SEED = 301  # 1-8, 101-105 and 201+ were looked at while developing
EXPECTED_USD_PER_RUN = 0.016

GatewayOpener = Callable[[SnapshotStore], AbstractAsyncContextManager[ToolGateway]]


def plan(first_seed: int = FIRST_SEED) -> list[tuple[Archetype, int]]:
    """TOTAL fixtures spread evenly over the archetypes."""
    each, extra = divmod(TOTAL, len(Archetype))
    return [
        (archetype, first_seed + n)
        for index, archetype in enumerate(Archetype)
        for n in range(each + (index < extra))
    ]


def fixture_name(archetype: Archetype, seed: int) -> str:
    return f"{archetype.value}-{seed}"


class Meter:
    """Totals what the wrapped model cost, including runs that later fail."""

    def __init__(self, inner: ModelClient) -> None:
        self.inner = inner
        self.spent_usd = 0.0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        response = await self.inner.complete(request)
        self.spent_usd += response.cost_usd(request.model) or 0.0
        return response


async def record_fixture(
    target: Path,
    truth: GroundTruth,
    alert: AlertEvent,
    open_gateway: GatewayOpener,
    model: ModelClient,
    settings: Settings,
    *,
    scripted: bool,
) -> InvestigationResult:
    """Records into a staging directory, so a failed run leaves no partial fixture behind and a
    re-recording cannot reuse the previous run's cached answers."""
    with tempfile.TemporaryDirectory() as directory:
        staging = Path(directory) / target.name
        store = SnapshotStore(bundle.blob_root(staging))
        async with open_gateway(store) as gateway:
            result = await bundle.record(staging, alert, gateway, model, settings)
        (staging / "expected.json").write_text(result.model_dump_json(indent=2) + "\n")
        # Snapshot URIs would otherwise publish this machine's directory layout.
        local = staging.resolve().as_uri() + "/"
        for name in ("calls.json", "expected.json"):
            path = staging / name
            path.write_text(path.read_text().replace(local, "bundle:///"))
        (staging / "truth.json").write_text(truth.model_dump_json(indent=2) + "\n")
        write_json(
            staging / "meta.json",
            {
                "scripted": scripted,
                "model": settings.model,
                "recorded_at": datetime.now(UTC).isoformat(),
            },
        )
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(staging, target)
    again = await bundle.replay(target)
    if again.model_dump(exclude={"manifest"}) != result.model_dump(exclude={"manifest"}):
        raise RuntimeError(f"{target.name} was saved but does not replay to the same result")
    return result


async def _record_scenario(
    target: Path,
    scenario: Scenario,
    data_dir: Path,
    model: ModelClient,
    settings: Settings,
    *,
    scripted: bool,
) -> InvestigationResult:
    # Imported here so offline users of record_fixture need neither ClickHouse nor MCP servers.
    import clickhouse_connect
    from git_server.server import build_server as git_server
    from mcp import Client
    from runbook_server.server import build_server as runbook_server
    from telemetry_server.server import build_server as telemetry_server

    public = data_dir / "scenarios" / scenario.scenario_id
    clickhouse = clickhouse_connect.get_client(
        host="localhost",
        port=8123,
        username=os.environ.get("TRIAGE_CLICKHOUSE_RO_USER", "triage_ro"),
        password=os.environ.get("TRIAGE_CLICKHOUSE_RO_PASSWORD", "triage_ro_local"),
        autogenerate_session_id=False,
    )

    @asynccontextmanager
    async def servers(store: SnapshotStore) -> AsyncIterator[ToolGateway]:
        async with (
            Client(telemetry_server(clickhouse, f"scn_{scenario.scenario_id}")) as telemetry,
            Client(git_server(public / "ledger.json")) as git,
            Client(runbook_server()) as runbooks,
        ):
            clients = {"telemetry": telemetry, "git": git, "runbooks": runbooks}
            yield RecordingGateway(clients, store)

    return await record_fixture(
        target, scenario.truth, scenario.alert, servers, model, settings, scripted=scripted
    )


async def record_all(
    chosen: list[tuple[Archetype, int]],
    out: Path,
    model: Meter,
    settings: Settings,
    *,
    scripted: bool,
    max_total_usd: float,
    concurrency: int,
) -> int:
    """Returns how many fixtures were not recorded."""
    from triage_world.seed import admin_client, database_name, load

    admin = admin_client()
    limit = asyncio.Semaphore(concurrency)
    missing = 0

    async def one(archetype: Archetype, seed: int, data_dir: Path) -> None:
        nonlocal missing
        name = fixture_name(archetype, seed)
        async with limit:
            if model.spent_usd >= max_total_usd:
                missing += 1
                print(f"{name}: not started, ${model.spent_usd:.3f} already spent")
                return
            scenario = generate(archetype, seed, datetime.now(UTC))
            try:
                load(scenario, admin, data_dir)
                result = await _record_scenario(
                    out / name, scenario, data_dir, model, settings, scripted=scripted
                )
            except Exception as error:  # one failure must not discard the other recordings
                missing += 1
                print(f"{name}: FAILED {type(error).__name__}: {error}"[:300])
                return
            finally:
                admin.command(f"DROP DATABASE IF EXISTS {database_name(scenario.scenario_id)}")
            print(
                f"{name}: {result.status.value} ({result.reason}), "
                f"correct={is_correct(scenario.truth, result)}, spent ${model.spent_usd:.3f}"
            )

    with tempfile.TemporaryDirectory() as directory:
        await asyncio.gather(*(one(a, s, Path(directory)) for a, s in chosen))
    tracing.flush()
    return missing


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="openai/gpt-6-luna")
    parser.add_argument("--only", nargs="+", help="fixture names or archetypes")
    parser.add_argument("--dry-run", action="store_true", help="scripted model; records nothing")
    parser.add_argument("--overwrite", action="store_true", help="re-record existing fixtures")
    parser.add_argument("--yes", action="store_true", help="agree to the printed cost")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument(
        "--max-total-usd",
        type=float,
        default=1.0,
        help="start no new run once this is spent; runs already in flight finish",
    )
    parser.add_argument("--first-seed", type=int, default=FIRST_SEED)
    parser.add_argument("--out", type=Path, help="write trial recordings somewhere else")
    args = parser.parse_args(argv)

    chosen = plan(args.first_seed)
    if args.only:
        wanted = set(args.only)
        known = {fixture_name(a, s) for a, s in chosen} | {a.value for a in Archetype}
        if unknown := wanted - known:
            raise SystemExit(f"unknown --only value(s): {', '.join(sorted(unknown))}")
        chosen = [(a, s) for a, s in chosen if wanted & {a.value, fixture_name(a, s)}]

    if args.dry_run:
        from activities.models import STUB_MODEL_NAME, InconclusiveStubModel
        from triage_reasoning.run import settings_for

        out = Path(tempfile.mkdtemp(prefix="triage-DRY-RUN-"))
        print(f"DRY RUN: scripted model, nothing is diagnosed. Writing to {out}")
        model = Meter(InconclusiveStubModel())
        settings = settings_for("multi", STUB_MODEL_NAME)
    else:
        from triage_reasoning.run import settings_for

        out = args.out or FIXTURES
        if not args.overwrite:
            chosen = [(a, s) for a, s in chosen if not (out / fixture_name(a, s)).exists()]
        if not chosen:
            print("every chosen fixture already exists; use --overwrite to record again")
            return
        if not os.environ.get("OPENAI_API_KEY"):
            raise SystemExit("OPENAI_API_KEY is not set. Live recording refused.")
        if args.model not in PRICES:
            raise SystemExit(f"no price for {args.model}")
        each = EXPECTED_USD_PER_RUN * PRICES[args.model][2] / PRICES["openai/gpt-6-luna"][2]
        print(
            f"{len(chosen)} runs x about ${each:.3f} = about "
            f"${len(chosen) * each:.2f} with {args.model}; "
            f"no new run starts after ${args.max_total_usd:.2f}"
        )
        if not args.yes:
            raise SystemExit("Re-run with --yes to spend it.")
        model = Meter(LiteLLMClient(retries=5))  # one 429 must not waste a paid run
        settings = settings_for("multi", args.model)

    missing = asyncio.run(
        record_all(
            chosen,
            out,
            model,
            settings,
            scripted=args.dry_run,
            max_total_usd=args.max_total_usd,
            concurrency=args.concurrency,
        )
    )
    print(f"{len(chosen) - missing}/{len(chosen)} recorded in {out}, ${model.spent_usd:.3f} spent")
    if missing:
        sys.exit(1)


if __name__ == "__main__":
    main()
