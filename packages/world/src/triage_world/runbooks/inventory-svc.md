# inventory-svc
Reserves stock. Holds a database pool of 20 connections.
## Diagnose
- Read "db pool stats" lines over time: steady climb suggests a leak or load, a step suggests a release.
## Mitigate
- Raise the pool limit within orders-db capacity, or restart to reclaim leaked connections.
