variable "scopes" {
  description = "Fixed key => resource ID the role applies to, one assignment each; empty assigns nothing"
  type        = map(string)
}

variable "role_definition_name" {
  description = "Built-in role name, e.g. Key Vault Secrets User"
  type        = string
}

variable "principal_id" {
  description = "Object ID of the principal that gets the role"
  type        = string
}

variable "principal_type" {
  description = "User, Group or ServicePrincipal"
  type        = string
  default     = "ServicePrincipal"
}
