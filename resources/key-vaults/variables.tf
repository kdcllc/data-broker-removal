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

variable "web_secret_names" {
  description = "The web UI's Key Vault secrets; keep equal to the web stack's *_kv_name variables"
  type        = list(string)
  default     = ["dbr-web-secret", "dbr-web-allowed-principal-ids", "dbr-web-auth-client-secret"]
}

variable "web_secrets_ready" {
  description = <<-EOT
    Grant the web UI's identity Key Vault Secrets User on each of web_secret_names.
    Passed by the workflow from the GitHub variable WEB_SECRETS_READY, not set in tfvars.
    Set it to true only after the owner has added those secrets: a role assignment at a
    secret's scope fails while the secret does not exist.
  EOT
  type        = bool
  default     = false
}

variable "mail_oauth_ready" {
  description = <<-EOT
    Let the job's identity set the mail vault's secret dbr-mail-oauth (and no other), so
    a job can write back a refreshed Outlook.com refresh token.
    Passed by the workflow from the GitHub variable MAIL_OAUTH_READY, not set in tfvars.
    Set it to true only after the first Outlook.com sign-in on the Mailbox page has
    created that secret: a role assignment at a secret's scope fails while the secret
    does not exist.
  EOT
  type        = bool
  default     = false
}

variable "search_key_ready" {
  description = <<-EOT
    Let the job's identity read the main vault's secret dbr-tavily-key (and no other),
    the Tavily search key.
    Passed by the workflow from the GitHub variable SEARCH_KEY_READY, not set in tfvars.
    Set it to true only after the owner has added that secret: a role assignment at a
    secret's scope fails while the secret does not exist.
  EOT
  type        = bool
  default     = false
}
