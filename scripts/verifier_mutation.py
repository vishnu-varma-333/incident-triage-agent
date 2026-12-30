"""Inject fabricated and genuine references into real evidence and count what the verifier does.

Needs `make up`. No model is involved. Usage: make mutation
"""

import asyncio
import json
import random
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import clickhouse_connect
from git_server.server import build_server as git_server
from mcp import Client
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from triage_reasoning.collect import collect_initial_evidence
from triage_reasoning.evidence import EvidenceBook
from triage_reasoning.schemas import Conclusion
from triage_reasoning.verifier import HEX, SERVICE, TIMESTAMP, verify
from triage_snapshots import InMemoryBlobStore, SnapshotStore
from triage_tools.gateway import RecordingGateway
from triage_world.archetypes import Archetype
from triage_world.scenario import Scenario, generate
from triage_world.seed import admin_client, database_name, load

PER_KIND = 100
OUTPUT = Path("docs/benchmarks/verifier.json")


def base(summary: str) -> Conclusion:
    return Conclusion(
        outcome="inconclusive",
        root_cause_service=None,
        culprit_sha=None,
        culprit_flag=None,
        summary=summary,
        observed_facts=[],
        ruled_out=[],
        gaps=[],
        proposed_action="none",
        rollback_plan=None,
        confidence=0.5,
    )


def _hex(rng: random.Random, length: int) -> str:
    """Unbiased, like a real ID: a short one is sometimes all digits."""
    return f"{rng.getrandbits(4 * length):0{length}x}"


def fabricated(rng: random.Random, now: datetime) -> dict[str, list[str]]:
    return {
        "commit_sha": [_hex(rng, 40) for _ in range(PER_KIND)],
        "short_sha": [_hex(rng, 8) for _ in range(PER_KIND)],
        "trace_id": [_hex(rng, 32) for _ in range(PER_KIND)],
        "timestamp": [
            (now - timedelta(days=30, seconds=rng.randrange(10**6))).strftime("%Y-%m-%dT%H:%M:%SZ")
            for _ in range(PER_KIND)
        ],
        "service": [
            f"{rng.choice(['billing', 'auth', 'search', 'ledger', 'mail'])}-"
            f"{rng.choice(['api', 'svc', 'service', 'db', 'cache'])}"
            for _ in range(PER_KIND)
        ],
    }


async def evidence_for(scenario: Scenario, ledger: Path) -> EvidenceBook:
    readonly = clickhouse_connect.get_client(
        host="localhost",
        port=8123,
        username="triage_ro",
        password="triage_ro_local",
        autogenerate_session_id=False,
    )
    async with (
        Client(telemetry_server(readonly, database_name(scenario.scenario_id))) as telemetry,
        Client(git_server(ledger)) as git,
        Client(runbook_server()) as runbooks,
    ):
        gateway = RecordingGateway(
            {"telemetry": telemetry, "git": git, "runbooks": runbooks},
            SnapshotStore(InMemoryBlobStore()),
        )
        return await collect_initial_evidence(gateway, scenario.alert)


async def main() -> None:
    admin = admin_client()
    now = datetime.now(UTC).replace(microsecond=0)
    rng = random.Random(7)
    caught: dict[str, list[int]] = {}
    genuine_total = genuine_rejected = 0
    with tempfile.TemporaryDirectory() as directory:
        for archetype in Archetype:
            scenario = generate(archetype, 41, now)
            load(scenario, admin, Path(directory))
            public = Path(directory) / "scenarios" / scenario.scenario_id
            book = await evidence_for(scenario, public / "ledger.json")
            admin.command(f"DROP DATABASE {database_name(scenario.scenario_id)}")
            alerting = scenario.alert.service_name

            for kind, tokens in fabricated(rng, now).items():
                tally = caught.setdefault(kind, [0, 0])
                for token in tokens:
                    report = verify(base(f"Cause involves {token} here."), book, alerting)
                    tally[0] += not report.ok
                    tally[1] += 1

            text = json.dumps([item.payload for item in book.items])
            genuine = sorted(
                set(TIMESTAMP.findall(text))
                | set(SERVICE.findall(text))
                | {t for t in HEX.findall(text) if len(t) in (32, 40)}
            )
            for token in genuine:
                genuine_total += 1
                genuine_rejected += not verify(base(f"Saw {token} here."), book, alerting).ok

    result = {
        "measured_at": now.isoformat(),
        "scenarios": len(Archetype),
        "fabricated_caught": {k: f"{c}/{n}" for k, (c, n) in caught.items()},
        "fabricated_caught_total": sum(c for c, _ in caught.values()),
        "fabricated_total": sum(n for _, n in caught.values()),
        "genuine_total": genuine_total,
        "genuine_wrongly_rejected": genuine_rejected,
    }
    OUTPUT.write_text(json.dumps(result, indent=2) + "\n")
    print(OUTPUT.read_text())


if __name__ == "__main__":
    asyncio.run(main())
