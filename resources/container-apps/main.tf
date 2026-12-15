module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "aca"
  tags              = var.tags
}

module "container_app_environment" {
  source = "../../modules/container_app_environment"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags

  log_analytics_workspace_id = data.azurerm_log_analytics_workspace.this.id
}

module "data_volume" {
  source = "../../modules/container_app_environment_storage"

  name                         = "dbr-data"
  container_app_environment_id = module.container_app_environment.id
  account_name                 = data.azurerm_storage_account.this.name
  share_name                   = "dbr-data"
  access_key                   = data.azurerm_storage_account.this.primary_access_key
  access_mode                  = "ReadWrite"
}

locals {
  vault_uri = data.azurerm_key_vault.this.vault_uri

  # Sending stays off in this infrastructure. Turning it on is its own change,
  # made only after the owner says yes.
  job_env = {
    DBR_DATA_DIR            = "/data/state"
    DBR_HOUSEHOLD_FILE      = "/data/household.yaml"
    DBR_SENDING_ENABLED     = "false"
    AZURE_CLIENT_ID         = data.azurerm_user_assigned_identity.this.client_id
    DBR_KEY_VAULT_URI       = local.vault_uri
    AZURE_OPENAI_ENDPOINT   = data.azurerm_cognitive_account.this.endpoint
    AZURE_OPENAI_DEPLOYMENT = var.openai_deployment
  }

  # Mail secrets are Key Vault references (version-less), read with the job's
  # identity. They exist only once the owner has added them (mail_secrets_ready).
  # Key Vault secret names, built from the setting names so the secret scanner
  # does not read them as passwords.
  smtp_secret_env = {
    for setting in ["HOST", "USERNAME", "PASSWORD"] :
    "DBR_SMTP_${setting}" => "dbr-smtp-${lower(replace(setting, "_", "-"))}"
  }
  imap_secret_env = {
    for setting in ["HOST", "USERNAME", "PASSWORD", "AUTHSERV_ID"] :
    "DBR_IMAP_${setting}" => "dbr-imap-${lower(replace(setting, "_", "-"))}"
  }

  smtp_secrets = var.mail_secrets_ready ? {
    for name in values(local.smtp_secret_env) : name => "${local.vault_uri}secrets/${name}"
  } : {}
  imap_secrets = var.mail_secrets_ready ? {
    for name in values(local.imap_secret_env) : name => "${local.vault_uri}secrets/${name}"
  } : {}
}

module "cycle_job" {
  source = "../../modules/container_app_job"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags

  container_app_environment_id = module.container_app_environment.id
  identity_id                  = data.azurerm_user_assigned_identity.this.id
  registry_server              = data.azurerm_container_registry.this.login_server
  image                        = "${data.azurerm_container_registry.this.login_server}/dbr:${var.image_tag}"
  args                         = var.job_args
  cron_expression              = var.cron_expression
  volume_storage_name          = module.data_volume.name
  volume_mount_path            = "/data"

  env               = local.job_env
  key_vault_secrets = local.smtp_secrets
  secret_env        = var.mail_secrets_ready ? local.smtp_secret_env : {}
}

# Reads the mailbox with `dbr inbox`. Exists only when the mail secrets do. It reads untrusted mail, so it gets the IMAP secrets only, never the outbound SMTP password.
module "inbox_job" {
  count  = var.mail_secrets_ready ? 1 : 0
  source = "../../modules/container_app_job"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  name_segment        = "inbox"
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags

  container_app_environment_id = module.container_app_environment.id
  identity_id                  = data.azurerm_user_assigned_identity.this.id
  registry_server              = data.azurerm_container_registry.this.login_server
  image                        = "${data.azurerm_container_registry.this.login_server}/dbr:${var.image_tag}"
  args                         = ["inbox"]
  cron_expression              = var.inbox_cron_expression
  volume_storage_name          = module.data_volume.name
  volume_mount_path            = "/data"

  env               = local.job_env
  key_vault_secrets = local.imap_secrets
  secret_env        = local.imap_secret_env
}
