data "azurerm_client_config" "current" {}

locals {
  # kv-{organization_name}-{resource}[-{name_segment}]-{environment}
  name = join("-", compact(["kv", var.organization_name, var.resource, var.name_segment, var.environment]))
}

# RBAC authorization only: no access policies. Purge protection keeps secrets
# recoverable if the vault is deleted by mistake.
resource "azurerm_key_vault" "this" {
  name                          = local.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  tenant_id                     = data.azurerm_client_config.current.tenant_id
  sku_name                      = "standard"
  rbac_authorization_enabled    = true
  purge_protection_enabled      = true
  soft_delete_retention_days    = var.soft_delete_retention_days
  public_network_access_enabled = true
  tags                          = var.tags

  lifecycle {
    # Key Vault names are global and 3 to 24 characters long.
    precondition {
      condition     = length(local.name) >= 3 && length(local.name) <= 24
      error_message = "The vault name must be 3 to 24 characters; shorten organization_name or name_segment."
    }
  }
}
