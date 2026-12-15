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
  #
  # The mailbox settings are not Container Apps secrets: each run reads them from the
  # mail vault with the job's identity (dbr.mail.vault), so a mailbox saved on the
  # owner's Mailbox page is used by the next run, with no apply. DBR_MAIL_VAULT_URI is
  # an address, not a secret. `dbr run` reads only the SMTP side and `dbr inbox` only
  # the IMAP side.
  job_env = {
    DBR_DATA_DIR            = "/data/state"
    DBR_HOUSEHOLD_FILE      = "/data/household.yaml"
    DBR_SENDING_ENABLED     = "false"
    AZURE_CLIENT_ID         = data.azurerm_user_assigned_identity.this.client_id
    DBR_KEY_VAULT_URI       = local.vault_uri
    DBR_MAIL_VAULT_URI      = data.azurerm_key_vault.mail.vault_uri
    AZURE_OPENAI_ENDPOINT   = data.azurerm_cognitive_account.this.endpoint
    AZURE_OPENAI_DEPLOYMENT = var.openai_deployment
  }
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

  env = local.job_env
}

# Reads the mailbox with `dbr inbox`. It always exists; until the owner saves the
# mailbox it reads nothing and exits cleanly. It reads untrusted mail, so its code
# fetches only the IMAP settings, never the outbound SMTP password.
module "inbox_job" {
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

  env = local.job_env
}

# The inbox job used to exist only behind a flag (count = 0 or 1). Where it was
# created that way, keep it rather than replace it.
moved {
  from = module.inbox_job[0]
  to   = module.inbox_job
}
