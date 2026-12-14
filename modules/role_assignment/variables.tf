variable "scope" {
  description = "Resource ID the role applies to"
  type        = string
}

variable "role_definition_name" {
  description = "Built-in role name, e.g. AcrPull"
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
