data "azurerm_resource_group" "this" {
  name = "rg-${var.resource}-${var.environment}"
}

data "azurerm_user_assigned_identity" "this" {
  name                = "id-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

data "azurerm_log_analytics_workspace" "this" {
  name                = "log-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# The mail vault: its address only, passed to the jobs as DBR_MAIL_VAULT_URI.
data "azurerm_key_vault" "mail" {
  name                = "kv-${var.organization_name}-${var.resource}-mail-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# The main vault: its address only, passed to the jobs as DBR_APP_VAULT_URI. The job
# reads one secret there, dbr-tavily-key.
data "azurerm_key_vault" "app" {
  name                = "kv-${var.organization_name}-${var.resource}-app-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

data "azurerm_container_registry" "this" {
  name                = "acr${var.organization_name}${var.resource}${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# The mount needs the account key; it is read at plan time and lives only in
# the encrypted remote state.
data "azurerm_storage_account" "this" {
  name                = "st${var.organization_name}${var.resource}${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# Local auth is off on the account, so the provider reads no keys here: it lists
# them only when local auth is enabled. Only the endpoint is used.
data "azurerm_cognitive_account" "this" {
  name                = "oai-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}
