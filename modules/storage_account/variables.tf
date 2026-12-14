variable "organization_name" {
  description = "The organization/project/company identifier used in resource naming"
  type        = string
}

variable "resource" {
  description = "The logical resource name segment used in naming (the workload)"
  type        = string
}

variable "environment" {
  description = "The environment for which the resource is being created (e.g., dev, test, prod)"
  type        = string
}

variable "location" {
  description = "The Azure region where the resource will be created"
  type        = string
}

variable "resource_group_name" {
  description = "Name of the resource group that holds the resource"
  type        = string
}

variable "replication_type" {
  description = "LRS, ZRS, GRS, ..."
  type        = string
  default     = "LRS"
}

variable "share_soft_delete_days" {
  description = "Days a deleted file share can be recovered"
  type        = number
  default     = 14
}

variable "tags" {
  description = "A map of tags to assign to the resource"
  type        = map(string)
  default     = {}
}
