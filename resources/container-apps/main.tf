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

  # Sending stays off in this infrastructure. Turning it on is its own change,
  # made only after the owner says yes.
  env = {
    DBR_DATA_DIR        = "/data/state"
    DBR_HOUSEHOLD_FILE  = "/data/household.yaml"
    DBR_SENDING_ENABLED = "false"
    AZURE_CLIENT_ID     = data.azurerm_user_assigned_identity.this.client_id
    DBR_KEY_VAULT_URI   = data.azurerm_key_vault.this.vault_uri
  }
}
