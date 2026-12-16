variable "resource" {
  description = "The logical resource name segment used in naming (the workload)"
  type        = string
}

variable "environment" {
  description = "The environment for which the resource is being created (prod)"
  type        = string
}

variable "location" {
  description = "The Azure region where the resource will be created"
  type        = string
}

variable "tags" {
  description = "A map of tags to assign to the resource"
  type        = map(string)
  default     = {}
}
