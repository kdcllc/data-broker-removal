variable "name" {
  description = "Deployment name that callers use"
  type        = string
}

variable "cognitive_account_id" {
  description = "Resource ID of the account that holds the deployment"
  type        = string
}

variable "model_name" {
  description = "Model name, e.g. gpt-5.4-mini"
  type        = string
}

variable "model_version" {
  description = "Model version"
  type        = string
}

variable "sku_name" {
  description = "Deployment SKU, e.g. DataZoneStandard"
  type        = string
}

variable "capacity" {
  description = "Capacity in thousands of tokens a minute"
  type        = number
}

variable "version_upgrade_option" {
  description = "How the model version moves when a new default appears"
  type        = string
  default     = "OnceNewDefaultVersionAvailable"
}
