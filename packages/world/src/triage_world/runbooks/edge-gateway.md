# edge-gateway
Routes traffic to checkout-api and catalog-api. It is usually where symptoms surface, not where they start.
## Diagnose
- Follow a failing trace_id downwards before blaming the gateway.
- Compare which upstream the 5xx/504 responses come from.
## Mitigate
- Revert the gateway only if errors began after its own deploy and upstreams are healthy.
