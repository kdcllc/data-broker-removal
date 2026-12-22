# name_segment "app": purge protection holds the old name kv-kdcllc-dbr-prod for 30 days
# after deletion, so the main vault takes a new name.
module "key_vault" {
  source = "../../modules/key_vault"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  name_segment        = "app"
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
  tags                = var.tags
}

# The job's identity holds no role on the main vault except one secret-scoped read,
# Key Vault Secrets User on dbr-tavily-key (job_reads_search_key below); the main vault
# holds the web UI's secrets. The vault-wide Secrets User grant it once had is still in
# the state as module.job_reads_secrets.azurerm_role_assignment.this. Each module here
# carries its own provider block, so with the module block gone Terraform cannot plan
# that deletion ("Provider configuration not present"). This empty placeholder brings
# the module's provider back: it assigns nothing, and the next apply deletes the old
# vault-wide grant. Remove the block in the change after that apply.
module "job_reads_secrets" {
  source = "../../modules/role_assignments"

  scopes               = {}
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

# The cycle job reads the Tavily search key, the main-vault secret dbr-tavily-key, which
# the owner adds (Terraform creates no secret). Key Vault Secrets User at that one
# secret's scope (<main vault id>/secrets/dbr-tavily-key), never on the vault. A role
# assignment needs its scope to exist, so this is off until the owner has added the
# secret and set the GitHub variable SEARCH_KEY_READY to true; the workflow passes it
# as search_key_ready. The Azure search switch is DBR_SEARCH_ENABLED (container-apps).
module "job_reads_search_key" {
  source = "../../modules/role_assignments"

  scopes = {
    for key, scope in { tavily = "${module.key_vault.id}/secrets/dbr-tavily-key" } :
    key => scope if var.search_key_ready
  }
  role_definition_name = "Key Vault Secrets User"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}

# The mail vault holds only the broker mailbox's settings (one JSON secret per side,
# SMTP and IMAP, and for Outlook.com the Microsoft sign-in), kept apart so the web UI
# can save them without any right on the main vault.
# Terraform creates the vault and its roles, never a secret: the owner saves the
# mailbox on the web UI's Mailbox page, so no value is in Terraform state.
module "mail_key_vault" {
  source = "../../modules/key_vault"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  name_segment        = "mail"
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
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

# With an Outlook.com mailbox, Microsoft may hand a job a new refresh token with each
# access token, and the job writes it back to dbr-mail-oauth (dbr.mail.oauth). Secrets
# User cannot set a secret, so the job holds Key Vault Secrets Officer on that one
# secret only (scope <mail vault id>/secrets/dbr-mail-oauth), never on the vault. A role
# assignment needs its scope to exist, so this is off until the owner has connected
# Outlook.com once on the Mailbox page (which creates the secret) and set the GitHub
# variable MAIL_OAUTH_READY to true; the workflow passes it as mail_oauth_ready. Until
# then a job's write-back fails by the error's class only and the run goes on.
module "job_writes_mail_oauth" {
  source = "../../modules/role_assignments"

  scopes = {
    for key, scope in { oauth = "${module.mail_key_vault.id}/secrets/dbr-mail-oauth" } :
    key => scope if var.mail_oauth_ready
  }
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}
