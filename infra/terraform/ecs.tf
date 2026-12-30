resource "aws_ecr_repository" "main" {
  for_each             = toset(["app", "opa"])
  name                 = "${var.name}/${each.key}"
  image_tag_mutability = "MUTABLE"
  force_delete         = true # images are rebuildable from the repository

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_cloudwatch_log_group" "main" {
  for_each          = toset(["api", "worker"])
  name              = "/ecs/${var.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_cluster" "main" {
  name = var.name
}

locals {
  app_image = "${aws_ecr_repository.main["app"].repository_url}:${var.image_tag}"

  # No password here: libpq reads PGPASSWORD, injected from the RDS-managed secret.
  pg_dsn = "postgresql://${aws_db_instance.main.username}@${aws_db_instance.main.address}:5432/${aws_db_instance.main.db_name}?sslmode=require"

  pg_password = { name = "PGPASSWORD", valueFrom = "${local.db_secret_arn}:password::" }

  logs = {
    for role in ["api", "worker"] : role => {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.main[role].name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = role
      }
    }
  }

  api_container = {
    name             = "api"
    image            = local.app_image
    essential        = true
    command          = ["python", "-m", "api_server", "--host", "0.0.0.0"]
    portMappings     = [{ containerPort = 8000, protocol = "tcp" }]
    logConfiguration = local.logs["api"]
    environment = [
      { name = "TRIAGE_PG_DSN", value = local.pg_dsn },
      { name = "TRIAGE_TEMPORAL_ADDRESS", value = var.temporal_address },
      { name = "TRIAGE_S3_ENDPOINT", value = "" },
      { name = "TRIAGE_S3_ACCESS_KEY", value = "" },
      { name = "TRIAGE_S3_SECRET_KEY", value = "" },
      { name = "TRIAGE_S3_BUCKET", value = aws_s3_bucket.snapshots.bucket },
    ]
    secrets = [
      local.pg_password,
      { name = "TRIAGE_WEBHOOK_SECRET", valueFrom = aws_secretsmanager_secret.app["webhook-secret"].arn },
      { name = "TRIAGE_APPROVER_TOKENS", valueFrom = aws_secretsmanager_secret.app["approver-tokens"].arn },
    ]
    healthCheck = {
      command     = ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3)"]
      interval    = 30
      timeout     = 5
      retries     = 3
      startPeriod = 30
    }
  }

  worker_container = {
    name             = "worker"
    image            = local.app_image
    essential        = true
    command          = ["python", "-m", "activities.main"]
    dependsOn        = [{ containerName = "opa", condition = "START" }]
    logConfiguration = local.logs["worker"]
    environment = concat(
      [
        { name = "TRIAGE_PG_DSN", value = local.pg_dsn },
        { name = "TRIAGE_TEMPORAL_ADDRESS", value = var.temporal_address },
        { name = "TRIAGE_OPA_URL", value = "http://127.0.0.1:8181" },
        { name = "TRIAGE_CLICKHOUSE_URL", value = var.clickhouse_url },
        { name = "TRIAGE_CLICKHOUSE_RO_USER", value = var.clickhouse_ro_user },
        # Empty endpoint and keys: real S3 with the task role.
        { name = "TRIAGE_S3_ENDPOINT", value = "" },
        { name = "TRIAGE_S3_ACCESS_KEY", value = "" },
        { name = "TRIAGE_S3_SECRET_KEY", value = "" },
        { name = "TRIAGE_S3_BUCKET", value = aws_s3_bucket.snapshots.bucket },
        { name = "TRIAGE_SCENARIO", value = var.scenario },
        { name = "TRIAGE_MODEL_MODE", value = var.model_mode },
        { name = "TRIAGE_MODEL", value = var.model },
      ],
      var.phoenix_endpoint == "" ? [] : [{ name = "TRIAGE_PHOENIX_ENDPOINT", value = var.phoenix_endpoint }],
    )
    secrets = concat(
      [
        local.pg_password,
        { name = "TRIAGE_CLICKHOUSE_RO_PASSWORD", valueFrom = aws_secretsmanager_secret.app["clickhouse-ro-password"].arn },
      ],
      var.model_mode == "live" ? [{ name = "OPENAI_API_KEY", valueFrom = aws_secretsmanager_secret.app["openai-api-key"].arn }] : [],
    )
  }

  opa_container = {
    name             = "opa"
    image            = "${aws_ecr_repository.main["opa"].repository_url}:${var.image_tag}"
    essential        = true
    logConfiguration = local.logs["worker"]
  }

  # One-off task: run it by hand after the first apply and after each schema change.
  migrate_container = {
    name             = "migrate"
    image            = local.app_image
    essential        = true
    command          = ["alembic", "upgrade", "head"]
    logConfiguration = local.logs["api"]
    environment      = [{ name = "TRIAGE_PG_DSN", value = local.pg_dsn }]
    secrets          = [local.pg_password]
  }

  task_definitions = {
    api     = { role = "api", cpu = 256, memory = 512, containers = [local.api_container] }
    worker  = { role = "worker", cpu = 512, memory = 1024, containers = [local.worker_container, local.opa_container] }
    migrate = { role = "api", cpu = 256, memory = 512, containers = [local.migrate_container] }
  }
}

resource "aws_ecs_task_definition" "main" {
  for_each = local.task_definitions

  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.execution[each.value.role].arn
  # Migrations call no AWS API, so they get no task role.
  task_role_arn         = each.key == "migrate" ? null : aws_iam_role.task[each.value.role].arn
  container_definitions = jsonencode(each.value.containers)

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }
}

resource "aws_ecs_service" "api" {
  name                   = "api"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.main["api"].arn
  desired_count          = var.api_desired_count
  launch_type            = "FARGATE"
  enable_execute_command = var.enable_exec

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.api.id]
    assign_public_ip = true # outbound only; this is what replaces a NAT gateway
  }

  dynamic "load_balancer" {
    for_each = var.enable_alb ? [1] : []
    content {
      target_group_arn = aws_lb_target_group.api[0].arn
      container_name   = "api"
      container_port   = 8000
    }
  }

  depends_on = [aws_lb_listener.https, aws_iam_role_policy.execution]
}

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.main["worker"].arn
  desired_count   = var.worker_desired_count
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = true
  }

  depends_on = [aws_iam_role_policy.execution, aws_iam_role_policy.worker_snapshots]
}
