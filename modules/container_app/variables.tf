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
  description = "Optional segment that tells apps of one workload apart, e.g. web"
  type        = string
  default     = ""
}

variable "resource_group_name" {
  description = "Name of the resource group that holds the resource"
  type        = string
}

variable "container_app_environment_id" {
  description = "Environment the app runs in"
  type        = string
}

variable "identity_id" {
  description = "User-assigned identity used for the registry pull and Key Vault references"
  type        = string
}

variable "registry_server" {
  description = "Login server of the registry that holds the image"
  type        = string
}

variable "container_name" {
  description = "Name of the container in the app"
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
  default     = 0.25
}

variable "memory" {
  description = "Memory for the container; must pair with cpu, e.g. 0.25 and 0.5Gi"
  type        = string
  default     = "0.5Gi"
}

variable "env" {
  description = "Plain environment variables. Never put secrets here."
  type        = map(string)
  default     = {}
}

variable "key_vault_secrets" {
  description = "App secret name => version-less Key Vault secret ID, read with identity_id"
  type        = map(string)
  default     = {}
}

variable "secret_env" {
  description = "Environment variable name => app secret name (from key_vault_secrets)"
  type        = map(string)
  default     = {}
}

variable "target_port" {
  description = "Port the container listens on"
  type        = number
}

variable "min_replicas" {
  description = "Fewest replicas; 0 scales to zero when idle"
  type        = number
  default     = 0
}

variable "max_replicas" {
  description = "Most replicas"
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
