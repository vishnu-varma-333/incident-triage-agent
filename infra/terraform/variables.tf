variable "name" {
  type        = string
  default     = "triage"
  description = "Prefix for every resource name."
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "api_desired_count" {
  type        = number
  default     = 0
  description = "Stays 0 until the image is pushed, secrets have values and migrations have run."
}

variable "worker_desired_count" {
  type    = number
  default = 0
}

variable "cpu_architecture" {
  type        = string
  default     = "ARM64"
  description = "Must match the platform the images were built for."

  validation {
    condition     = contains(["ARM64", "X86_64"], var.cpu_architecture)
    error_message = "cpu_architecture must be ARM64 or X86_64."
  }
}

variable "image_tag" {
  type    = string
  default = "latest"
}

# --- External services this configuration does not run ----------------------

variable "temporal_address" {
  type        = string
  description = "host:port of a Temporal frontend. The app connects without TLS or API key."
}

variable "clickhouse_url" {
  type        = string
  description = "http(s)://host:port of ClickHouse, port included."

  validation {
    condition     = can(regex("^https?://[^/@]+:[0-9]+/?$", var.clickhouse_url))
    error_message = "clickhouse_url must be http(s)://host:port with no credentials in it."
  }
}

variable "clickhouse_ro_user" {
  type    = string
  default = "triage_ro"
}

variable "phoenix_endpoint" {
  type        = string
  default     = ""
  description = "Optional Phoenix OTLP gRPC endpoint (plaintext, no API key is wired)."
}

# --- Worker behaviour --------------------------------------------------------

variable "scenario" {
  type        = string
  description = "Seeded scenario ID the worker investigates; its ledger must be in the image."

  validation {
    condition     = can(regex("^[0-9a-zA-Z_]+$", var.scenario))
    error_message = "scenario must be a scenario ID."
  }
}

variable "model_mode" {
  type        = string
  default     = "stub"
  description = "stub and replay cost nothing; live calls the model provider."

  validation {
    condition     = contains(["stub", "replay", "live"], var.model_mode)
    error_message = "model_mode must be stub, replay or live."
  }
}

variable "model" {
  type    = string
  default = "openai/gpt-6-luna"
}

# --- Access ------------------------------------------------------------------

variable "enable_alb" {
  type        = bool
  default     = false
  description = "Public HTTPS load balancer for the API. Adds a fixed monthly cost."
}

variable "certificate_arn" {
  type        = string
  default     = ""
  description = "ACM certificate for the HTTPS listener; required with enable_alb."
}

variable "alb_ingress_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

variable "enable_exec" {
  type        = bool
  default     = false
  description = "ECS Exec on the API task, for SSM port forwarding when there is no ALB."
}

# --- Data --------------------------------------------------------------------

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_skip_final_snapshot" {
  type        = bool
  default     = true
  description = "true: terraform destroy deletes the database with no snapshot."
}

variable "log_retention_days" {
  type    = number
  default = 7
}
