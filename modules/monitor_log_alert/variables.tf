variable "name" {
  description = "Name of the alert rule"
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

variable "workspace_id" {
  description = "Resource ID of the Log Analytics workspace the query runs against"
  type        = string
}

variable "description" {
  description = "What the alert means"
  type        = string
  default     = ""
}

variable "query" {
  description = "Log query; the alert fires when it returns more than the threshold"
  type        = string
}

variable "evaluation_frequency" {
  description = "How often the query runs (ISO 8601)"
  type        = string
  default     = "PT15M"
}

variable "window_duration" {
  description = "Time span the query covers (ISO 8601)"
  type        = string
  default     = "PT30M"
}

variable "severity" {
  description = "Alert severity, 0 (critical) to 4 (verbose)"
  type        = number
  default     = 2
}

variable "auto_mitigation_enabled" {
  description = "Resolve the alert when the query stops returning rows"
  type        = bool
  default     = true
}

variable "threshold" {
  description = "Fires when the row count is greater than this"
  type        = number
  default     = 0
}

variable "skip_query_validation" {
  description = "Skip checking the query at apply; the log table may not exist yet"
  type        = bool
  default     = true
}

variable "action_group_ids" {
  description = "Resource IDs of the action groups to notify"
  type        = list(string)
}

variable "tags" {
  description = "A map of tags to assign to the resource"
  type        = map(string)
  default     = {}
}
