"""Small live evaluation: seed fresh scenarios, investigate each, score against the answer key.

Usage: make evaluate   (needs OPENAI_API_KEY in .env; spends real money)
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from triage_reasoning.run import investigate, settings_for
from triage_world.archetypes import Archetype
from triage_world.scenario import generate
from triage_world.seed import admin_client, database_name, load

# The scoring rules are shared with the offline evals.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
from scoring import is_correct, wrong_closure, wrong_proposal


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.environ.get("TRIAGE_MODEL", "openai/gpt-6-luna"))
    parser.add_argument("--seeds", type=int, nargs="+", default=[1])
    parser.add_argument("--mode", choices=["multi", "single"], default="multi")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--label", default="latest", help="names the report file")
    args = parser.parse_args()
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is not set. Add it to .env (git-ignored).")

    admin = admin_client()
    limit = asyncio.Semaphore(args.concurrency)

    async def one(seed: int, archetype: Archetype, data_dir: Path) -> dict[str, Any]:
        async with limit:
            scenario = generate(archetype, seed, datetime.now(UTC))
            load(scenario, admin, data_dir)
            started = time.perf_counter()
            try:
                settings = settings_for(args.mode, args.model)
                result = await investigate(scenario.scenario_id, data_dir, settings, args.mode)
            except Exception as error:  # one provider error must not discard the other runs
                return {
                    "archetype": archetype.value,
                    "seed": seed,
                    "error": f"{type(error).__name__}: {error}"[:300],
                }
            finally:
                admin.command(f"DROP DATABASE {database_name(scenario.scenario_id)}")
            run: dict[str, Any] = {
                "archetype": archetype.value,
                "seed": seed,
                "correct": is_correct(scenario.truth, result),
                "status": result.status.value,
                "reason": result.reason,
                "verified": bool(result.verification and result.verification.ok),
                "revisions": result.revisions,
                "seconds": round(time.perf_counter() - started, 1),
                "tokens": result.usage.tokens,
                "tool_calls": result.usage.tool_calls,
                "cost_usd": result.cost_usd,
                "agent_calls": result.agent_calls,
                # A wrong proposal is the dangerous miss: count it separately from escalations.
                "wrong_proposal": wrong_proposal(scenario.truth, result),
                "wrong_closure": wrong_closure(scenario.truth, result),
            }
            print(json.dumps(run), flush=True)
            # Enough to diagnose a miss without digging through the model cache.
            run["conclusion"] = result.conclusion.model_dump() if result.conclusion else None
            run["tool_errors"] = list(result.tool_errors)
            found = result.verification.violations if result.verification else ()
            run["violations"] = [v.model_dump() for v in found]
            return run

    with tempfile.TemporaryDirectory() as directory:
        runs = await asyncio.gather(
            *(one(seed, a, Path(directory)) for seed in args.seeds for a in Archetype)
        )

    failed = [r for r in runs if "error" in r]
    for run in failed:
        print(json.dumps(run))
    runs = [r for r in runs if "error" not in r]
    costs = [r["cost_usd"] for r in runs if r["cost_usd"] is not None]
    report = {
        "measured_at": datetime.now(UTC).isoformat(),
        "model": args.model,
        "mode": args.mode,
        "scenarios": len(runs),
        "failed_to_run": len(failed),
        "correct": sum(r["correct"] for r in runs),
        "verified": sum(r["verified"] for r in runs),
        "needed_revision": sum(r["revisions"] > 0 for r in runs),
        "wrong_proposals": sum(r["wrong_proposal"] for r in runs),
        "wrong_closures": sum(r["wrong_closure"] for r in runs),
        "concurrency": args.concurrency,
        "median_seconds": statistics.median(r["seconds"] for r in runs),
        "median_tokens": statistics.median(r["tokens"] for r in runs),
        "total_cost_usd": round(sum(costs), 5) if len(costs) == len(runs) else None,
        "runs": runs,
    }
    output = Path(f"docs/benchmarks/eval-{args.label}-{args.model.split('/')[-1]}.json")
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{report['correct']}/{report['scenarios']} correct -> {output}")


if __name__ == "__main__":
    asyncio.run(main())
