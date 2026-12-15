locals {
  upstream_rg = {
    "identity"           = "rg-${var.organization_name}-${var.resource}-id-${var.environment}"
    "observability"      = "rg-${var.organization_name}-${var.resource}-obs-${var.environment}"
    "key-vaults"         = "rg-${var.organization_name}-${var.resource}-kv-${var.environment}"
    "container-registry" = "rg-${var.organization_name}-${var.resource}-acr-${var.environment}"
    "storage"            = "rg-${var.organization_name}-${var.resource}-st-${var.environment}"
    "openai"             = "rg-${var.organization_name}-${var.resource}-oai-${var.environment}"
  }
}

data "azurerm_user_assigned_identity" "this" {
  name                = "id-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["identity"]
}

data "azurerm_log_analytics_workspace" "this" {
  name                = "log-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["observability"]
}

data "azurerm_key_vault" "this" {
  name                = "kv-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["key-vaults"]
}

# The mail vault: its address only, passed to the jobs as DBR_MAIL_VAULT_URI.
data "azurerm_key_vault" "mail" {
  name                = "kv-${var.organization_name}-${var.resource}-mail-${var.environment}"
  resource_group_name = local.upstream_rg["key-vaults"]
}

data "azurerm_container_registry" "this" {
  name                = "acr${var.organization_name}${var.resource}${var.environment}"
  resource_group_name = local.upstream_rg["container-registry"]
}

# The mount needs the account key; it is read at plan time and lives only in
# the encrypted remote state.
data "azurerm_storage_account" "this" {
  name                = "st${var.organization_name}${var.resource}${var.environment}"
  resource_group_name = local.upstream_rg["storage"]
}

# Local auth is off on the account, so the provider reads no keys here: it lists
# them only when local auth is enabled. Only the endpoint is used.
data "azurerm_cognitive_account" "this" {
  name                = "oai-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["openai"]
}
