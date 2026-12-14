variable "name" {
  description = "Name of the environment storage"
  type        = string
}

variable "container_app_environment_id" {
  description = "Environment the storage is linked to"
  type        = string
}

variable "account_name" {
  description = "Storage account that holds the share"
  type        = string
}

variable "share_name" {
  description = "Azure Files share to mount"
  type        = string
}

variable "access_key" {
  description = "Storage account key used for the mount"
  type        = string
  sensitive   = true
}

variable "access_mode" {
  description = "ReadOnly or ReadWrite"
  type        = string
  default     = "ReadWrite"
}
