variable "organization_name" {
  description = "The organization/project/company identifier used in resource naming"
  type        = string
}

variable "resource" {
  description = "The logical resource name segment used in naming (the workload)"
  type        = string
}

variable "environment" {
  description = "The environment for which the resource is being created (prod)"
  type        = string
}

variable "name_segment" {
  description = "Optional segment that tells jobs of one workload apart, e.g. inbox"
  type        = string
  default     = null
}

variable "location" {
  description = "The Azure region where the resource will be created"
  type        = string
}

variable "resource_group_name" {
  description = "Name of the resource group that holds the resource"
  type        = string
}

variable "container_app_environment_id" {
  description = "Environment the job runs in"
  type        = string
}

variable "identity_id" {
  description = "User-assigned identity used for the registry pull and Azure access"
  type        = string
}

variable "registry_server" {
  description = "Login server of the registry that holds the image"
  type        = string
}

variable "container_name" {
  description = "Name of the container in the job"
  type        = string
  default     = "main"
}

variable "image" {
  description = "Full image reference, registry/name:tag"
  type        = string
}

variable "args" {
  description = "Arguments passed to the image's entrypoint"
  type        = list(string)
  default     = []
}

variable "cpu" {
  description = "vCPU for the container (Consumption: 0.25 steps)"
  type        = number
  default     = 0.5
}

variable "memory" {
  description = "Memory for the container; must pair with cpu, e.g. 0.5 and 1Gi"
  type        = string
  default     = "1Gi"
}

variable "env" {
  description = "Plain environment variables. Never put secrets here."
  type        = map(string)
  default     = {}
}

variable "key_vault_secrets" {
  description = "Job secret name => version-less Key Vault secret ID, read with identity_id"
  type        = map(string)
  default     = {}
}

variable "secret_env" {
  description = "Environment variable name => job secret name (from key_vault_secrets)"
  type        = map(string)
  default     = {}
}

variable "cron_expression" {
  description = "Cron schedule in UTC; null or empty keeps the job manual"
  type        = string
  default     = null
}

variable "replica_timeout_in_seconds" {
  description = "Longest a run may take"
  type        = number
  default     = 3600
}

variable "replica_retry_limit" {
  description = "Retries for a failed run"
  type        = number
  default     = 1
}

variable "volume_storage_name" {
  description = "Environment storage to mount as the data volume; null mounts nothing"
  type        = string
  default     = null
}

variable "volume_mount_path" {
  description = "Where the data volume is mounted in the container"
  type        = string
  default     = "/data"
}

variable "tags" {
  description = "A map of tags to assign to the resource"
  type        = map(string)
  default     = {}
}
