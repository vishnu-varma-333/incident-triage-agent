output "ecr_repository_urls" {
  value = { for key, repo in aws_ecr_repository.main : key => repo.repository_url }
}

output "region" {
  value = var.region
}

output "cluster_name" {
  value = aws_ecs_cluster.main.name
}

output "migrate_task_definition" {
  value = aws_ecs_task_definition.main["migrate"].arn
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "worker_security_group_id" {
  value = aws_security_group.worker.id
}

output "api_security_group_id" {
  value = aws_security_group.api.id
}

output "vpc_id" {
  value       = aws_vpc.main.id
  description = "Peer this with wherever Temporal and ClickHouse run."
}

output "snapshot_bucket" {
  value = aws_s3_bucket.snapshots.bucket
}

output "secret_names" {
  value = { for key, secret in aws_secretsmanager_secret.app : key => secret.name }
}

output "alb_dns_name" {
  value = var.enable_alb ? aws_lb.main[0].dns_name : null
}
