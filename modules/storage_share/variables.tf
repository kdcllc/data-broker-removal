variable "name" {
  description = "Share name"
  type        = string
}

variable "storage_account_id" {
  description = "Resource ID of the storage account that holds the share"
  type        = string
}

variable "quota_gb" {
  description = "Maximum size of the share in GB"
  type        = number
  default     = 5
}
