# checkout-api
Orchestrates cart validation and order placement. Depends on payments-svc, inventory-svc, flag-service, orders-db.
## Diagnose
- Latency: check slow statements from orders-db and recent schema migrations.
- Errors: group by feature flag attribute before suspecting a deploy.
## Mitigate
- Bad release: revert the commit; a dropped index must be recreated with a forward migration.
- Flag-related errors: disable the flag.
