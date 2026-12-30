# catalog-api
Cache-aside product reads from redis-cache and orders-db.
## Diagnose
- Short error bursts during instance restarts are expected. Confirm current error rate before acting.
## Mitigate
- If recovered within 60 seconds and healthy now, close with no action.
