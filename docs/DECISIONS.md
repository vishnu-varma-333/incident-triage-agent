# Architecture decisions

Each entry: what was decided, why, and what it costs.

## ADR-001 — SeaweedFS instead of MinIO for local S3
The spec pinned MinIO. On 2026-12-29 its Docker images could not be pulled (Docker Hub repository gone, no manifest on quay.io) and `minio/minio` on GitHub is archived. SeaweedFS (Apache-2.0, maintained) serves the same S3 API. Code depends only on S3, so AWS S3 in the cloud is unchanged. Cost: S3 behaviour must be tested rather than assumed; integration tests cover conditional writes, including 32 concurrent writers.

## ADR-002 — Temporal dev server with a persisted SQLite file
`temporal server start-dev --db-filename` gives server plus UI in one small container with history surviving restarts. Cost: not a production topology; the cloud deployment needs its own decision (Temporal Cloud or self-hosted) in Phase 6.

## ADR-003 — One *active* incident per fingerprint, not a unique fingerprint
The blueprint had `fingerprint TEXT UNIQUE`, which would block the same problem from ever recurring. A partial unique index covers only non-terminal rows. It also closes two races: concurrent first alerts (one insert loses and attaches), and alerts either side of a time-bucket boundary (the active incident wins over the new bucket). `workflow_id` takes a `recurrence` suffix for a problem that returns within the same bucket.

## ADR-004 — `evidence_snapshots` keyed by `(incident_id, snapshot_id)`
Snapshot IDs are content hashes, so two incidents can record identical responses. A global primary key would reject the second.

## ADR-005 — No capture time inside the hashed snapshot
Including it would give every retry a new ID and break idempotency. Capture time lives in Postgres.

## ADR-006 — ClickHouse TTL and relative seed times
TTL is `toDateTime(timestamp) + INTERVAL 14 DAY`. Fixed-date fixtures would be purged, so the Phase 2 seeder must place events relative to now. Added an `otel_traces` table, which the blueprint's trace tools need but did not define.

## ADR-007 — Extra tables: `alert_events`, `audit_log`
`alert_events` records every coalesced alert (dedupes redelivery, gives the alert count). `audit_log` is append-only, enforced by triggers. Limit: a database superuser can still drop the triggers; this guards against application bugs, not a hostile DBA.

## ADR-008 — Every active state may escalate to a human
Failing closed must be reachable from anywhere. `AWAITING_APPROVAL` is reachable only from `POLICY_CHECK`.

## ADR-009 — OpenTelemetry Collector deferred to Phase 2
It had nothing to receive until telemetry existed. Done in ADR-014.

## ADR-010 — One ClickHouse database per scenario
Isolation without a scenario column the model could read and guess from. Cost: many databases; dropped after tests.

## ADR-011 — Snapshot in the gateway, not in each MCP server
One choke point, works with third-party servers. Cost: nothing forces callers to use it yet.

## ADR-012 — Faults change only leaf behaviour
Cascades emerge from timeouts and retries, so symptoms are not hand-written to match the answer.

## ADR-013 — Replay is read-only
`ReplaySource.take` returns the recorded reference; the earlier version re-wrote payloads to recompute it.

## ADR-014 — Collector feeds Null tables and materialized views
Keeps our narrow schema without forking the exporter or storing rows twice. Cost: the raw column list must be updated if a new exporter version adds columns, so the image is pinned.

## Open questions (decide in the named phase)
- *(resolved by ADR-017)* **P3/P5 offline evals:** snapshots cover tool calls, not model calls. CI needs recorded LLM responses for a deterministic gate, plus a separate live-model eval for the real `pass@1`.
- *(partly resolved by ADR-017; budget counters in heartbeats still open for P4)* **P3 retries:** a retried reasoning activity would repeat model calls and reset budget counters. Cache model responses by request hash and carry usage in heartbeat details.
- *(resolved, see notes 15)* **P3 verifier scope:** "the SHA exists in a snapshot" does not prove the claim. Also check relations: SHA belongs to that service, deploy precedes error onset.

## ADR-015 — OpenAI through LiteLLM, default `gpt-6-luna`
Chosen by the project owner. LiteLLM keeps the provider swappable. Cheapest current tier for development; prices are recorded in `llm.py` with their date, and unknown models report cost as null.

## ADR-016 — The model returns queries as data, not tool calls
Our code executes them, so every call passes the recording gateway and the schema closes the set of tools and parameters.

## ADR-017 — Cache model responses by request hash
Answers the two open questions on offline replay and retry cost. Cost: a prompt change invalidates the cache.

## ADR-018 — One verification-driven revision
The conclusion may be rewritten once with the violations listed. It is bounded and budgeted, not an error retry. Revisions are counted so the first-pass rate can be measured.

## ADR-019 — Phoenix authentication stays enabled
The tracing client sends a local-only key instead of turning auth off.

## ADR-020 — Give the agent comparison tools before tuning prompts further
`error_rate_by_attribute` answers "with or without the change?". The causality rule now allows a change that amplifies an existing fault. The answer key was not edited after seeing results, although it is arguably strict for pool exhaustion.

## ADR-021 — Orchestrated multi-agent design, single agent kept as control
Requested by the project owner. Fixed graph: three parallel specialists with code-enforced tool scopes and isolated evidence, a critic, a lead. It departs from nothing in the spec's invariants (LangGraph still runs inside one activity; no free-form agent chat UI). Cost: about three times the model calls per round and a larger budget. Whether it is better is an empirical question answered in METRICS.md.

## ADR-022 — The API signals, only the workflow decides
Approve and reject return 202 "submitted". The one status the API writes is escalation of an incident whose workflow closed without an outcome, so that it cannot absorb later alerts.

## ADR-023 — Withhold unverified text at the activity boundary
The full result stays available to the evaluation script; what is stored and served omits an unverified conclusion. Violations are kept as "blocked citations".

## ADR-024 — Workflow tests use the compose Temporal server
The time-skipping test server downloads a binary during tests. Cost: these tests are integration tests and use short real timers.

## ADR-025 — Flag changes are ordered against the alert, not error onset
Rollouts amplify faults already present at low percentages (see ADR-020), so only a change made after the alert is ruled out.

## ADR-026 — Blocked proposals stay PENDING
No human decided them. The incident status POLICY_BLOCKED is what says they cannot be approved.

## ADR-027 — Approvals are actions on an incident, not a separate `/approvals` resource
The blueprint listed `/approvals`. The API has `POST /incidents/{id}/approve` and `/reject`, with `proposal_id` in the body: a decision only makes sense for one incident's current proposal. Cost: there is no endpoint listing pending approvals; a client filters `GET /incidents` by status.

## ADR-028 — The proposal is assembled in code after verification
The blueprint's graph ends `verify_claims_deterministically` → `draft_remediation`. Here the lead agent names an action and rollback plan inside its conclusion, the verifier checks the whole conclusion, and only then does plain code build the proposal (`Investigator._finish`). There is no `draft_remediation` node. This way no model writes anything after verification.

## ADR-029 — Recovery must be proven by current data, and spend is capped
A benign verdict merges every metrics snapshot (worst reading per minute) and needs the last three minutes to reach the alert, be error-free and be within 3x the window's quiet p99. The earlier rule accepted any clean window. Each investigation also has a cost ceiling ($0.10 by default); a model with no listed price is refused. The ceiling is per attempt and can be overshot by one parallel fan-out.

## ADR-030 — Offline replay uses self-contained recording bundles
CI replays each investigation from a directory of content-addressed snapshots and model replies, not from ClickHouse (its 14-day TTL would expire the data). The model cache is keyed by the full request, so any prompt or tool-plan change fails the replay and requires re-recording.

## ADR-031 — Evaluation is deterministic, and the accuracy gate is manual for now
DeepEval runs custom code metrics with no LLM judge. SPEC.md expects `pytest evals/` to enforce pass@1 >= 85%; here that needs `TRIAGE_EVAL_GATE=1` (`make eval-gate`) and is not in CI, because the 30 recorded incidents score 21/30, below target. Add it to CI once the recordings pass. Promptfoo is configured but has not been run.

## ADR-032 — The remediation plan text is written by code
The model picks an action from a fixed list; code writes the plan from verified fields. Model free text, which can carry instructions planted in logs, never reaches the approver as an instruction.

## ADR-033 — Console: polling, in-memory token, manifest-scoped snapshot reads
Status is polled rather than streamed. The approver token is never stored. The one new endpoint serves only snapshot IDs in that incident's manifest, and all evidence renders as plain text.

## ADR-034 — AWS deployment is partial and cheap by default
Temporal and ClickHouse are external endpoints; no NAT gateway; desired counts 0; stub model. S3 uses the task role when no endpoint or keys are set. The SPEC exit gate (a clean `terraform plan`) is not met: only offline validate and mocked tests have run.

## ADR-035 — Accuracy fixes after the first 30-incident run
The verifier treats timestamps in a cited query's arguments as known (not ids or service names). Prompts define the root cause service and require citations that contain every stated name and time. Deploy records carry `migrations_run`, and the flag scenario records its 0-to-10% step. The last two change the simulator, so scores before and after are not a pure agent comparison.
