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

variable "web_auth_client_id" {
  description = <<-EOT
    Application (client) ID of the web UI's Entra app registration. No default and
    never committed: the web workflow passes the WEB_AUTH_CLIENT_ID variable of the
    prod GitHub environment as TF_VAR_web_auth_client_id (see docs/DEPLOY.md).
  EOT
  type        = string

  validation {
    condition     = can(regex("^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$", var.web_auth_client_id))
    error_message = "Set WEB_AUTH_CLIENT_ID in the prod GitHub environment to the app registration's client ID."
  }
}

# The three secrets must exist in the vault, and the key-vaults stack must have
# granted this app's identity read on each, before this stack is applied.
# Keep these names equal to web_secret_names in the key-vaults stack.
variable "web_secret_kv_name" {
  description = "Key Vault secret holding DBR_WEB_SECRET (signs the web UI's CSRF cookie)"
  type        = string
  default     = "dbr-web-secret"
}

variable "web_allowed_principal_ids_kv_name" {
  description = "Key Vault secret holding DBR_WEB_ALLOWED_PRINCIPAL_IDS (comma-separated object IDs)"
  type        = string
  default     = "dbr-web-allowed-principal-ids"
}

variable "web_auth_client_secret_kv_name" {
  description = "Key Vault secret holding the web UI app registration's client secret"
  type        = string
  default     = "dbr-web-auth-client-secret"
}

variable "dns_zone_name" {
  description = "The existing DNS zone the web UI's hostname lives in (only read, never changed)"
  type        = string
}

variable "dns_zone_resource_group_name" {
  description = "Resource group of that DNS zone"
  type        = string
}

variable "web_subdomain" {
  description = "Subdomain of the zone for the web UI; the hostname is <web_subdomain>.<dns_zone_name>"
  type        = string

  # One plain label: "@" or "*" would write the zone's own address or its wildcard,
  # which serve the owner's other sites.
  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", var.web_subdomain))
    error_message = "Use one DNS label of lowercase letters, digits and hyphens, such as dbr; never @ or *."
  }
}
