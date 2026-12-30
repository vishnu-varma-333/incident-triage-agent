# SPEC.md — Autonomous Production Incident Triage & Root-Cause Investigator

Product intent, domain world and state vocabulary: `PROJECT_CONTEXT.md`. Deviations: `docs/DECISIONS.md`.

## 1. System identity and invariants
An event-driven, crash-resumable AI incident investigator that ingests production alerts, coalesces alert storms into a single incident DAG, gathers read-only telemetry/diffs via MCP servers, runs bounded hypothesis-and-contradiction reasoning, and pauses for human approval before emitting any remediation proposal.

1. **Temporal owns durability; LangGraph owns bounded reasoning.** Never put retry loops, approval wait timers, or direct DB writes inside LangGraph nodes.
2. **Deterministic replay.** Every external tool call writes a content-addressed JSON snapshot to S3. CI must be able to replay any historical incident offline using only snapshots.
3. **Zero unverified evidence.** Every commit SHA, service name, trace ID, and timestamp in the final report is verified against the run's recorded snapshots before surfacing to a human.
4. **Fail-closed remediation.** No direct production mutations. Any rollback/PR/flag-change proposal must pass OPA and wait on a Temporal Signal from a human approver (with expiry TTL).
5. **Hard stop conditions.** `max_steps`, `max_tool_calls`, `token_budget`, and `no_new_evidence` transition cleanly to `NEEDS_HUMAN_INVESTIGATION`.

## 2. Pinned stack
| Layer | Technology | Responsibility |
|---|---|---|
| API & Workers | Python 3.12, uv, FastAPI, Pydantic v2, httpx | Webhook ingestion, approval API, SSE/polling status |
| Durable orchestration | Temporal (Python SDK) | Coalescing workflows, heartbeats, HITL signals, timers, replay |
| Reasoning core | LangGraph (inside a single Temporal Activity) | Specialist, critic and lead agents (ADR-021); bounded evidence synthesis |
| Tool protocol | MCP Python SDK | Read-only tool servers (telemetry, git, runbooks) |
| Telemetry store | OpenTelemetry Collector + ClickHouse (MergeTree) | Logs, traces, latency/error-rate queries |
| State & snapshots | PostgreSQL 16 + S3 (SeaweedFS locally, ADR-001) | Incident ledger, audit log, immutable snapshots |
| Policy | OPA (Rego over HTTP) | Blast radius, environment, rollback preconditions |
| Model routing & tracing | LiteLLM + Arize Phoenix (OpenInference) | Provider-agnostic calls, token/cost ceilings, tracing |
| Eval & chaos | pytest, DeepEval, Promptfoo, fault injection | pass@1, zero hallucinated citations, worker-kill tests |
| IaC & UI | Terraform (ECS Fargate, RDS, S3, IAM) + React/Vite/Tailwind | AWS deployment + timeline/approval console |

## 3. Repository layout
```
apps/{api,worker,mcp_servers/{telemetry_server,git_server,runbook_server}}
packages/{domain,snapshots,reasoning,policies}
evals/{fixtures,chaos}
infra/{clickhouse,postgres,terraform}
ui/
```

## 4. Schemas and contracts
- ClickHouse: `infra/clickhouse/init.sql`.
- Postgres: `infra/postgres/migrations/` (tables `incidents`, `alert_events`, `evidence_snapshots`, `hypotheses`, `remediation_proposals`).

### Workflow (`IncidentTriageWorkflow`)
1. Receives coalesced `IncidentEvent`; `workflow_id = incident-{fingerprint}-{time_bucket}`; duplicates attach via `signal_with_start`.
2. `collect_initial_evidence` activity: MCP calls, snapshots to S3, returns manifest.
3. `run_reasoning_graph` activity: `form_hypotheses` → `fetch_targeted_evidence` → `critic_contradiction_check` → `verify_claims_deterministically` → `draft_remediation`.
4. `evaluate_opa_policy` activity.
5. `workflow.wait_condition` for `approve_remediation` / `reject_remediation` with durable timeout (30 min).
6. Record audit outcome; never execute unapproved writes.

## 5. Phases
| Phase | Scope | Exit gate |
|---|---|---|
| 1 Local infra & domain contracts | docker-compose, Pydantic models, migrations, S3 snapshot client | stack healthy; `pytest packages/domain packages/snapshots` passes |
| 2 Outage seeder & MCP servers | Seed 5 archetypes into ClickHouse + mock Git/deploy store; 3 read-only MCP servers | `pytest apps/mcp_servers` verifies typed outputs and snapshot hashing |
| 3 Reasoning + claim verifier | Bounded LangGraph, HypothesisLedger, budget guard, verifier | `pytest packages/reasoning` fails on injected fake SHA, passes grounded |
| 4 Temporal + OPA + FastAPI | Workflow/activities, coalescing, Rego gate, HMAC webhook, approvals | 20 duplicate alerts → 1 workflow → HITL pause → approve via API |
| 5 Replay, chaos, eval CI | 30 fixtures, Replayer, DeepEval, Promptfoo, SIGKILL harness | `pytest evals/` ≥85% pass@1, 0% unverified citations |
| 6 UI & Terraform | Timeline, snapshot viewer, approve/reject; Terraform + destroy.sh | `terraform plan` clean; 2-minute demo recording |
