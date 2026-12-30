locals {
  roles = toset(["api", "worker"])

  db_secret_arn = aws_db_instance.main.master_user_secret[0].secret_arn

  # What ECS may inject into each service. The migration task reuses the api role.
  injected_secrets = {
    api = [
      local.db_secret_arn,
      aws_secretsmanager_secret.app["webhook-secret"].arn,
      aws_secretsmanager_secret.app["approver-tokens"].arn,
    ]
    worker = concat(
      [local.db_secret_arn, aws_secretsmanager_secret.app["clickhouse-ro-password"].arn],
      var.model_mode == "live" ? [aws_secretsmanager_secret.app["openai-api-key"].arn] : [],
    )
  }

  image_repositories = {
    api    = [aws_ecr_repository.main["app"].arn]
    worker = [aws_ecr_repository.main["app"].arn, aws_ecr_repository.main["opa"].arn]
  }

  assume_ecs_tasks = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Execution roles: what ECS needs to start a task.
resource "aws_iam_role" "execution" {
  for_each           = local.roles
  name               = "${var.name}-${each.key}-execution"
  assume_role_policy = local.assume_ecs_tasks
}

resource "aws_iam_role_policy" "execution" {
  for_each = local.roles
  name     = "start-task"
  role     = aws_iam_role.execution[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # This action does not support resource scoping.
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = local.image_repositories[each.key]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.main[each.key].arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = local.injected_secrets[each.key]
      },
    ]
  })
}

# Task roles: what the running code may do. The API only reads snapshots.
resource "aws_iam_role" "task" {
  for_each           = local.roles
  name               = "${var.name}-${each.key}-task"
  assume_role_policy = local.assume_ecs_tasks
}

resource "aws_iam_role_policy" "worker_snapshots" {
  name = "snapshots"
  role = aws_iam_role.task["worker"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # No delete: snapshots are write-once.
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.snapshots.arn}/*"
      },
      {
        # Without it a missing key reads as AccessDenied, not NoSuchKey.
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.snapshots.arn
      },
    ]
  })
}

# The console's snapshot viewer reads evidence; the API never writes it.
resource "aws_iam_role_policy" "api_snapshots" {
  name = "read-snapshots"
  role = aws_iam_role.task["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.snapshots.arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.snapshots.arn
      },
    ]
  })
}

resource "aws_iam_role_policy" "api_exec" {
  count = var.enable_exec ? 1 : 0
  name  = "ecs-exec"
  role  = aws_iam_role.task["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      # These actions do not support resource scoping.
      Effect = "Allow"
      Action = [
        "ssmmessages:CreateControlChannel",
        "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel",
        "ssmmessages:OpenDataChannel",
      ]
      Resource = "*"
    }]
  })
}
