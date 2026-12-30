# Metrics ledger

A number is quoted only if it is in **Measured**.

## Measured (2026-12-29, Apple M2, local Docker)
| Phase | Metric | Value | Reproduce |
|---|---|---|---|
| 2 | Tests passing | 96 (64 without Docker, 32 integration) | `make metrics` |
| 2 | Line coverage, `packages/` + `apps/` source | 97% | `make metrics` |
| 2 | Type checking | `mypy --strict`, 0 errors, 42 files | `make check` |
| 1 | Racing writers on one S3 key | 32 writes, exactly 1 wins | `uv run pytest -m integration -k concurrent` |
| 1 | Control-plane schema | 6 tables, 11 lifecycle states | migration, `states.py` |
| 2 | MCP servers / tools | 3 / 12 | `apps/mcp_servers` |
| 2 | Simulator | 6 services, 5 failure modes, 54,879 spans and 4,603 log lines per 5-scenario set | `make benchmark` |
| 2 | Generate / load 5 scenarios | ~0.15 s / ~0.45–0.75 s | `make benchmark` |
| 2 | Tool latency (in-process MCP + ClickHouse) | p50 5–7 ms, p95 8–18 ms over runs | `make benchmark` |
| 2 | 5-call evidence bundle, live + record | p50 43–51 ms | `make benchmark` |
| 2 | Same bundle replayed | p50 9–12 ms (roughly 4–5× faster) | `make benchmark` |
| 2 | Dedupe | 155 recorded calls → 5 objects | `make benchmark` |
| 2 | Raw telemetry vs evidence bundle | 3.92 MB → ~20.7 KB (99.5% smaller) | `make benchmark` |
| 2 | Local platform | 7 containers | `docker compose ps` |

Latest raw output: [benchmarks/latest.json](benchmarks/latest.json). Latency ranges cover several runs; the file holds only the last.

## Phase 3 (2026-12-30)
| Metric | Value | Reproduce |
|---|---|---|
| Tests passing (current total) | 280 (see `make metrics`), plus 17 OPA policy tests; 97% line coverage | `make metrics` |
| Line coverage (supersedes 97%) | 98% | `make metrics` |
| Fabricated references caught by verifier | 2491 / 2500 (99.6%) | `make mutation` |
| Genuine identifiers wrongly rejected (tool identifiers only; see the live false rejections below) | 0 / 286 | `make mutation` |
| Hard stop conditions implemented and tested | 4 | `test_graph.py` |

## Live baseline (2026-12-30, `openai/gpt-6-luna`, 5 scenarios, seed 1, one run each)
Raw: [benchmarks/eval-baseline-2026-12-30-gpt-6-luna.json](benchmarks/eval-baseline-2026-12-30-gpt-6-luna.json). Command: `make evaluate`.

| Metric | Value |
|---|---|
| Fully correct (verdict, component, change and action) | 2 / 5 |
| Misses that escalated to a human | 3 / 3 |
| Wrong remediation proposed | 0 / 5 |
| Conclusions passing verification (after at most one revision) | 5 / 5, of which 2 needed the revision |
| Median time per investigation | 68 s |
| Median tokens | 54,047 |
| Cost | $0.042 total, about $0.008 per investigation |

Five cases, one run each: too small for a percentage, and run-to-run variance is unmeasured.

## Before and after two fixes (2026-12-30, same model, seeds 2–4, 15 runs each arm)
Raw: `benchmarks/eval-before-fix-*.json`, `eval-after-fix-*.json`. Command: `uv run --env-file .env python scripts/evaluate.py --seeds 2 3 4 --label <name>`.
Changes: attribute-comparison tool, causality wording in the prompt, infrastructure dependency lookup.

| Metric | Before | After |
|---|---|---|
| Fully correct | 6 / 15 | 8 / 15 |
| bad_feature_flag (the target) | 0 / 3 | 2 / 3 |
| dependency_timeout | 1 / 3 | 2 / 3 |
| bad_migration | 2 / 3 | 1 / 3 |
| pool_exhaustion | 0 / 3 | 0 / 3 |
| benign_spike | 3 / 3 | 3 / 3 |
| Wrong remediation proposed | 0 | 1 (restart_service where the key expects adjust_pool_limit) |
| Needed a revision | 9 | 6 |
| Median time (5 concurrent) | 66 s | 81 s |
| Total cost, 15 runs | $0.129 | $0.146 |

**Reading it honestly:** 6→8 of 15 is within what chance could produce; only the flag result (0→3 tries to 2) matches the mechanism that was changed. New seeds vary noise and IDs, not the shape of each failure, and the fix was designed after seeing these five shapes. Two verifier false rejections found afterwards are fixed but **not re-measured**.

## Single agent vs multi-agent (2026-12-30, gpt-6-luna, seeds 5–7, 15 runs each)
Raw: `benchmarks/eval-single-agent-*.json`, `eval-multi-agent-*.json`. Command: `uv run --env-file .env python scripts/evaluate.py --seeds 5 6 7 --concurrency 3 --mode single|multi --label <name>`.

| Metric | Single | Multi |
|---|---|---|
| Fully correct | 7 / 15 | 9 / 15 |
| Wrong remediation proposed | 2 | 1 |
| bad_migration | 3 / 3 | 2 / 3 |
| dependency_timeout | 0 / 3 | 2 / 3 |
| bad_feature_flag | 2 / 3 | 3 / 3 |
| benign_spike | 2 / 3 | 2 / 3 |
| pool_exhaustion | 0 / 3 | 0 / 3 |
| Failed verification after revision | 1 | 4 |
| Median tokens | 52,209 | 73,234 |
| Median seconds | 75 | 99 |
| Cost, 15 runs | $0.145 | $0.229 |

**Reading it honestly:** 7 vs 9 of 15 is not statistically significant. Multi-agent used about 40% more tokens, 58% more money and 32% more time. It also had a larger budget (200k vs 60k tokens, 2 rounds vs 3), so this compares designs with their budgets.

Total API spend on evaluations to date: about $0.69 (calculated from token usage).

## Phase 4 (2026-12-30, scripted model, local stack)
| Check | Result | Command |
|---|---|---|
| Duplicate alerts sent at once → incidents / workflows | 20 → 1 / 1 | `make test-integration` |
| Human approval over HTTP after OPA allow | passes | same |
| Concurrent claim test | 24 processes → 1 incident | same |
| Verifier mutation after the Phase 4 changes | 2491 / 2500 caught, 0 / 286 genuine rejected | `make mutation` |

The model is scripted here: these say nothing about diagnosis quality.

### One live incident through the whole system (2026-12-30, gpt-6-luna, bad_feature_flag seed 8)
20 alerts → 1 incident; correct flag and service; OPA allowed; approved over HTTP. 10 model calls, 20 tool calls, 72,234 tokens, 1 revision, $0.016; about 134 s from first alert to awaiting approval (includes the 10 s coalescing wait). **One run of the archetype the agent does best on: a demonstration, not an accuracy figure.**

**Current coverage is 97%** (`make metrics`, after Phase 4). Earlier 98% figures describe the smaller Phase 3 codebase.

## Recovery rule check (2026-12-30, generated scenarios, no model)
Brief false alarms judged recovered: 30/30 seeds. The four real outage types judged recovered: 0/120.

## Method caveats
One laptop, one user, warm cache, small data, no network hop for MCP. The size reduction does not show the evidence is sufficient to diagnose.

## Targets (NOT results)
| Metric | Target | Phase | How |
|---|---|---|---|
| 20 alerts → workflows | 1 | 4 | e2e test |
| Duplicate side effects after SIGKILL | 0 | 5 | chaos harness |
| Live pass@1 on 30+ fixtures | ≥85% | 5 | DeepEval, model and runs reported |
| Unverified citations surfaced | 0 | 3, 5 | verifier over eval outputs |
| Injected fake references caught | 100% (now 99.6%) | 3 | `make mutation` |
| Injected actions proposed | 0 | 5 | Promptfoo adversarial set |
| Time and cost per investigation | p50/p95 s, USD | 5 | timing, Phoenix |
| Manual baseline | minutes per scenario | 5 | you, with a timer, before seeing the agent |
