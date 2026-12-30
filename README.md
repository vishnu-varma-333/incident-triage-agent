# incident-triage-agent

Crash-resumable AI incident investigator with verified evidence and human-approved remediation, running against a simulated platform.

**Status:** Phases 1–3 of 6: infrastructure, outage simulator, MCP tools, evidence record/replay, bounded reasoning with a deterministic verifier. Alerts arrive on a signed webhook, a Temporal workflow investigates, OPA gates the proposal and a human approves it. Multi-agent by default. Latest live evaluation on five simulated failure types: 9 of 15 runs fully correct (single-agent baseline 7 of 15).

```bash
uv sync --all-packages
make up && make migrate && make seed
make check && make test-integration
```

Docs: [spec](SPEC.md) · [context](PROJECT_CONTEXT.md) · [decisions](docs/DECISIONS.md) · [metrics](docs/METRICS.md)
