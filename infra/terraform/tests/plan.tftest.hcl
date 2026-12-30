# Offline: the AWS provider is mocked, so "apply" creates nothing and needs no credentials.
mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b"] }
  }
  mock_resource "aws_db_instance" {
    defaults = {
      address = "db.mock.internal"
      master_user_secret = [{
        secret_arn    = "arn:aws:secretsmanager:us-east-1:111111111111:secret:rds-mock"
        secret_status = "active"
        kms_key_id    = "mock"
      }]
    }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::triage-snapshots-mock" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/mock" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:mock" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:us-east-1:111111111111:repository/mock" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:mock" }
  }
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/mock:1" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/mock/1" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/mock/1" }
  }
}

variables {
  temporal_address = "temporal.internal:7233"
  clickhouse_url   = "https://clickhouse.internal:8443"
  scenario         = "abc123"
  # Everything optional is on, so the checks below cover every resource.
  enable_alb      = true
  enable_exec     = true
  model_mode      = "live"
  certificate_arn = "arn:aws:acm:us-east-1:111111111111:certificate/mock"
}

run "database_is_private_and_encrypted" {
  assert {
    condition     = aws_db_instance.main.publicly_accessible == false
    error_message = "RDS must not be public."
  }
  assert {
    condition     = aws_db_instance.main.storage_encrypted
    error_message = "RDS storage must be encrypted."
  }
  assert {
    condition     = aws_db_instance.main.manage_master_user_password && aws_db_instance.main.password == null
    error_message = "The database password must not pass through Terraform."
  }
}

run "bucket_is_private_and_encrypted" {
  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.snapshots.block_public_acls,
      aws_s3_bucket_public_access_block.snapshots.block_public_policy,
      aws_s3_bucket_public_access_block.snapshots.ignore_public_acls,
      aws_s3_bucket_public_access_block.snapshots.restrict_public_buckets,
    ])
    error_message = "All four public access blocks must be on."
  }
  assert {
    condition     = one(one(aws_s3_bucket_server_side_encryption_configuration.snapshots.rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    error_message = "The bucket must be encrypted."
  }
}

# Covers every aws_iam_role_policy in iam.tf; add new ones to this list.
run "no_wildcard_iam_actions" {
  assert {
    condition = alltrue(flatten([
      for document in concat(
        [for p in aws_iam_role_policy.execution : p.policy],
        [aws_iam_role_policy.worker_snapshots.policy],
        [aws_iam_role_policy.api_snapshots.policy],
        aws_iam_role_policy.api_exec[*].policy,
        ) : [
        for statement in jsondecode(document).Statement : [
          for action in flatten([statement.Action]) :
          statement.Effect == "Allow" && !strcontains(action, "*")
        ]
      ]
    ]))
    error_message = "IAM policies must list exact actions."
  }
  # Resource "*" only where AWS offers no resource scoping.
  assert {
    condition = alltrue(flatten([
      for document in concat(
        [for p in aws_iam_role_policy.execution : p.policy],
        [aws_iam_role_policy.worker_snapshots.policy],
        [aws_iam_role_policy.api_snapshots.policy],
        aws_iam_role_policy.api_exec[*].policy,
        ) : [
        for statement in jsondecode(document).Statement : [
          for action in flatten([statement.Action]) :
          action == "ecr:GetAuthorizationToken" || startswith(action, "ssmmessages:")
        ] if contains(flatten([statement.Resource]), "*")
      ]
    ]))
    error_message = "Unscoped resource on an action that supports scoping."
  }
}

run "only_the_load_balancer_is_open_to_the_internet" {
  assert {
    condition = alltrue([
      for rule in concat(
        values(aws_vpc_security_group_ingress_rule.db),
        aws_vpc_security_group_ingress_rule.api_from_alb,
      ) : rule.cidr_ipv4 == null && rule.cidr_ipv6 == null && rule.referenced_security_group_id != null
    ])
    error_message = "API and database ingress must come from a security group."
  }
  assert {
    condition = alltrue([
      for rule in aws_vpc_security_group_ingress_rule.alb_https :
      rule.security_group_id == aws_security_group.alb[0].id && rule.from_port == 443 && rule.to_port == 443
    ])
    error_message = "Open ingress is allowed only on the load balancer's HTTPS port."
  }
  assert {
    condition = alltrue([
      for group in [aws_security_group.api, aws_security_group.worker, aws_security_group.db, aws_security_group.alb[0]] :
      length(coalesce(group.ingress, [])) == 0
    ])
    error_message = "No inline ingress rules: they would escape the checks above."
  }
}

run "secrets_are_injected_not_written" {
  assert {
    condition = alltrue(flatten([
      for definition in aws_ecs_task_definition.main : [
        for container in jsondecode(definition.container_definitions) : [
          for item in lookup(container, "environment", []) :
          !contains(["PGPASSWORD", "OPENAI_API_KEY", "TRIAGE_WEBHOOK_SECRET", "TRIAGE_APPROVER_TOKENS", "TRIAGE_CLICKHOUSE_RO_PASSWORD"], item.name)
        ]
      ]
    ]))
    error_message = "Secret values belong in secrets[].valueFrom."
  }
}

run "defaults_are_cheap_and_closed" {
  variables {
    enable_alb      = false
    enable_exec     = false
    model_mode      = "stub"
    certificate_arn = ""
  }
  assert {
    condition     = aws_ecs_service.api.desired_count == 0 && aws_ecs_service.worker.desired_count == 0
    error_message = "Nothing should run until asked."
  }
  assert {
    condition     = length(aws_lb.main) == 0 && length(aws_vpc_security_group_ingress_rule.alb_https) == 0
    error_message = "No load balancer by default."
  }
  assert {
    condition     = !strcontains(aws_ecs_task_definition.main["worker"].container_definitions, "OPENAI_API_KEY")
    error_message = "A free model mode must not require the provider key."
  }
}

run "alb_without_certificate_is_refused" {
  command = plan
  variables {
    certificate_arn = ""
  }
  expect_failures = [aws_lb_listener.https]
}

run "the_api_can_only_read_snapshots" {
  assert {
    condition = alltrue(flatten([
      for statement in jsondecode(aws_iam_role_policy.api_snapshots.policy).Statement : [
        for action in flatten([statement.Action]) : contains(["s3:GetObject", "s3:ListBucket"], action)
      ]
    ]))
    error_message = "The API must not write or delete evidence."
  }
}
