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

variable "image_tag" {
  description = "Tag of the dbr image an app or job is created with; the Image workflow moves it after that"
  type        = string
  default     = "latest"
}

variable "job_args" {
  description = "Arguments to the dbr entrypoint. `check` validates setup and reaches no broker; `scheduled` is the 15-minute check that follows the owner's schedule and the Run page's requests."
  type        = list(string)
  default     = ["check"]
}

variable "cron_expression" {
  description = "Cron schedule in UTC; null keeps the job manual"
  type        = string
  default     = null
}

variable "openai_deployment" {
  description = "Name of the model deployment the job calls (set by the openai stack)"
  type        = string
  default     = "match"
}

variable "inbox_cron_expression" {
  description = "Cron schedule in UTC for the inbox job; null keeps it manual"
  type        = string
  default     = null
}
