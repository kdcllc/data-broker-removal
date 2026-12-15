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
  description = "Optional segment that tells identities of one workload apart, e.g. web"
  type        = string
  default     = ""
}

variable "location" {
  description = "The Azure region where the resource will be created"
  type        = string
}

variable "resource_group_name" {
  description = "Name of the resource group that holds the resource"
  type        = string
}

variable "tags" {
  description = "A map of tags to assign to the resource"
  type        = map(string)
  default     = {}
}
