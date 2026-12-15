module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "kv"
  tags              = var.tags
}

module "key_vault" {
  source = "../../modules/key_vault"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

# The job reads secrets in the main vault with its identity. (The mailbox settings
# are in the mail vault below.)
module "job_reads_secrets" {
  source = "../../modules/role_assignment"

  scope                = module.key_vault.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}

# The web UI's identity reads only its own three secrets, each granted at the
# secret's own scope. A role assignment needs its scope to exist, so this is off
# until the owner has added the three secrets (docs/DEPLOY.md, Web UI) and set the
# GitHub variable WEB_SECRETS_READY to true; the workflow passes it as
# web_secrets_ready. No pull request is needed.
module "web_reads_its_secrets" {
  source = "../../modules/role_assignments"

  scopes = {
    for name in var.web_secret_names : name => "${module.key_vault.id}/secrets/${name}"
    if var.web_secrets_ready
  }
  role_definition_name = "Key Vault Secrets User"
  principal_id         = data.azurerm_user_assigned_identity.web.principal_id
}

# The mail vault holds only the broker mailbox's settings (one JSON secret per side,
# SMTP and IMAP), kept apart so the web UI can save them without any right on the main
# vault.
# Terraform creates the vault and its roles, never a secret: the owner saves the
# mailbox on the web UI's Mailbox page, so no value is in Terraform state.
module "mail_key_vault" {
  source = "../../modules/key_vault"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  name_segment        = "mail"
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

# The web UI saves the mailbox settings. Key Vault Secrets Officer is the smallest
# built-in role that may set a secret (it also reads them, which the connection check
# needs when the password field is left blank); it is scoped to the mail vault only.
module "web_writes_mail_secrets" {
  source = "../../modules/role_assignment"

  scope                = module.mail_key_vault.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_user_assigned_identity.web.principal_id
}

# The jobs read the mailbox settings at run time with their identity.
module "job_reads_mail_secrets" {
  source = "../../modules/role_assignment"

  scope                = module.mail_key_vault.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}
