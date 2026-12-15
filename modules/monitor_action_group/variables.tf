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

variable "resource_group_name" {
  description = "Name of the resource group that holds the resource"
  type        = string
}

variable "short_name" {
  description = "Short name shown in notifications (12 characters at most)"
  type        = string
  default     = "dbr-alerts"
}

variable "email_address" {
  description = "Address that receives the alerts"
  type        = string
  sensitive   = true
}

variable "tags" {
  description = "A map of tags to assign to the resource"
  type        = map(string)
  default     = {}
}
