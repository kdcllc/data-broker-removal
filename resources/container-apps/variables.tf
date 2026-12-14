variable "organization_name" {
  description = "The organization/project/company identifier used in resource naming"
  type        = string
}

variable "resource" {
  description = "The logical resource name segment used in naming (the workload)"
  type        = string
}

variable "environment" {
  description = "The environment for which the stack is deployed (e.g., dev, test, prod)"
  type        = string
}

variable "location" {
  description = "The Azure region where resources in this stack will be created"
  type        = string
}

variable "tags" {
  description = "A map of tags to assign to resources in this stack"
  type        = map(string)
  default     = {}
}

variable "image_tag" {
  description = "Tag of the dbr image in the registry"
  type        = string
  default     = "latest"
}

variable "job_args" {
  description = "Arguments to the dbr entrypoint. `check` validates setup and reaches no broker."
  type        = list(string)
  default     = ["check"]
}

variable "cron_expression" {
  description = "Cron schedule in UTC; null keeps the job manual"
  type        = string
  default     = null
}
