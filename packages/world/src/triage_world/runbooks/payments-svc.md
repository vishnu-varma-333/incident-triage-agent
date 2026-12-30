# payments-svc
Charges payment intents through the external psp-gateway (2 s timeout, 2 retries).
## Diagnose
- Retries multiply load on a slow provider. Check psp-gateway latency first.
## Mitigate
- Provider outage: no code change helps. Escalate to the provider; consider reducing retries.
