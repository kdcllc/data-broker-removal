variable "organization_name" {
  description = "The organization/project/company identifier used in resource naming"
  type        = string
}

variable "resource" {
  description = "The logical resource name segment used in naming (the workload)"
  type        = string
}

variable "environment" {
  description = "The environment for which the stack is deployed (prod)"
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

variable "deployment_name" {
  description = "Deployment name the job calls"
  type        = string
  default     = "match"
}

variable "model_name" {
  description = "Model to deploy"
  type        = string
  default     = "gpt-5.4-mini"
}

variable "model_version" {
  description = "Model version"
  type        = string
  default     = "2026-03-17"
}

variable "deployment_sku_name" {
  description = "Deployment SKU; DataZoneStandard keeps processing in the US"
  type        = string
  default     = "DataZoneStandard"
}

variable "deployment_capacity" {
  description = "Capacity in thousands of tokens a minute"
  type        = number
  default     = 30
}
