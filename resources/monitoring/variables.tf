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

variable "alert_email" {
  description = "Address that receives the alerts; set from a pipeline secret, never committed"
  type        = string
  sensitive   = true

  validation {
    condition     = can(regex("@", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "budget_amount" {
  description = "Monthly budget in USD for this app's resource groups"
  type        = number
  default     = 25
}

variable "budget_start_date" {
  description = "First day of a month, not before the month the budget is created in (RFC 3339)"
  type        = string
}
