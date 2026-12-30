# AWS deployment (Terraform)

**Status: never applied.** `fmt`, `validate` and `terraform test` with a mocked provider pass,
and the images build and start locally. No plan or apply has run against an AWS account, so
AWS-side errors (quotas, engine versions, IAM gaps, ARM64 image pulls) are still possible.

## What it creates

VPC with two public and two private subnets (no NAT gateway), S3 gateway endpoint, ECS Fargate
services `api` and `worker` (the worker task carries an OPA sidecar), a one-off `migrate` task,
RDS Postgres 16 (private, encrypted), an encrypted private S3 snapshot bucket, two ECR
repositories, CloudWatch log groups, Secrets Manager secrets and per-service IAM roles.
An HTTPS load balancer is optional and off by default.

## What it does NOT cover

A working investigation needs more than this creates.

| Dependency | What you must do |
|---|---|
| Temporal | Run it yourself and set `temporal_address`. The app connects with **no TLS and no API key**, so Temporal Cloud will not work without a code change, and the endpoint must be private (for example a host in this VPC or a peered one). Never expose it publicly. |
| ClickHouse | Run or rent one and set `clickhouse_url`. Apply `infra/clickhouse/init.sql`, but **change the local passwords in it first**, and seed scenarios with `python -m triage_world.seed` using `TRIAGE_CLICKHOUSE_URL`, `_USER`, `_PASSWORD`. The seeder connects in plain HTTP or by port only; TLS seeding is untested. |
| OPA | Covered: sidecar in the worker task, policy baked into its image. |
| Phoenix | Optional `phoenix_endpoint` (plaintext gRPC, no API key wired). |
| OTel Collector | Not deployed. The app does not send it anything; it only serves live telemetry ingestion into ClickHouse. |
| UI | Not deployed. |
| Also absent | Autoscaling, multi-AZ, WAF, DNS records, alarms, remote Terraform state, image build and push in CI. |

The git ledger is a file baked into the image, so a new scenario means a rebuild. The worker
investigates one scenario (`scenario`). The app connects to Postgres as the RDS master user.

## Deploy

These commands create billable resources.

```sh
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # edit it; no secret values
terraform init
terraform apply                                # desired counts are 0: nothing runs yet
```

Set the secret values. They are never in Terraform code or state. Avoid leaving them in shell
history (`--secret-string file://path` works too):

```sh
aws secretsmanager put-secret-value --secret-id triage/webhook-secret        --secret-string '...'
aws secretsmanager put-secret-value --secret-id triage/approver-tokens       --secret-string 'name:token'
aws secretsmanager put-secret-value --secret-id triage/clickhouse-ro-password --secret-string '...'
aws secretsmanager put-secret-value --secret-id triage/openai-api-key        --secret-string '...'  # model_mode=live only
```

Build and push, from the repository root (match `cpu_architecture`; default ARM64):

```sh
registry=<account>.dkr.ecr.<region>.amazonaws.com
aws ecr get-login-password | docker login --username AWS --password-stdin "$registry"
docker build --platform linux/arm64 -f infra/docker/app.Dockerfile \
  --build-context scenarios=data/scenarios -t "$registry/triage/app:latest" .
docker build --platform linux/arm64 -f infra/docker/opa.Dockerfile -t "$registry/triage/opa:latest" .
docker push "$registry/triage/app:latest" && docker push "$registry/triage/opa:latest"
```

Migrate, then start the services:

```sh
aws ecs run-task --cluster "$(terraform output -raw cluster_name)" --launch-type FARGATE \
  --task-definition "$(terraform output -raw migrate_task_definition)" \
  --network-configuration "awsvpcConfiguration={subnets=[$(terraform output -json public_subnet_ids | tr -d '[]"')],securityGroups=[$(terraform output -raw api_security_group_id)],assignPublicIp=ENABLED}"
# check the task exited 0 (logs: /ecs/triage/api), then
terraform apply -var api_desired_count=1 -var worker_desired_count=1
```

Put the counts in `terraform.tfvars` afterwards, or the next apply scales back to 0.

### Reaching the API

* Default: no inbound access. Set `enable_exec = true` and port-forward with SSM
  (`aws ssm start-session` with `AWS-StartPortForwardingSession`, target
  `ecs:<cluster>_<task-id>_<runtime-id>`; needs the Session Manager plugin).
* `enable_alb = true` with `certificate_arn`: public HTTPS. Narrow `alb_ingress_cidrs`.

### Database password

RDS generates it into Secrets Manager and ECS injects it as `PGPASSWORD`. Rotation is set to
365 days because running tasks do not pick up a new value: after any rotation, force a new
deployment of both services.

## Monthly cost (estimate)

Approximate us-east-1 on-demand list prices from memory, not checked against the pricing pages
or a bill. 730 hours, ARM64.

| Item | Both services at 1 | Counts at 0 |
|---|---|---|
| Fargate api (0.25 vCPU, 0.5 GB) | ~$7 | 0 |
| Fargate worker + OPA (0.5 vCPU, 1 GB) | ~$14 | 0 |
| 2 public IPv4 addresses | ~$7 | 0 |
| RDS db.t4g.micro + 20 GB gp3 | ~$14 | ~$14 |
| 5 secrets | ~$2 | ~$2 |
| S3, ECR, logs at low volume | ~$1 | <$1 |
| **Total** | **~$45** | **~$17** |

The ALB adds roughly $25 (load balancer plus its two public IPs) even with counts at 0.
Excluded: Temporal, ClickHouse, model API usage, data transfer, tax, and any free-tier credit.

## Tear down

```sh
./destroy.sh
```

It shows the destroy plan, asks for confirmation, empties the snapshot bucket, then destroys.
It deletes the database and all snapshots. To keep a final database snapshot, apply
`db_skip_final_snapshot=false` first.

## Offline checks

`make tf-fmt tf-test` (no credentials; the provider is mocked).
