data "azurerm_client_config" "current" {}

# RBAC authorization only: no access policies. Purge protection keeps secrets
# recoverable if the vault is deleted by mistake.
resource "azurerm_key_vault" "this" {
  name                          = "kv-${var.organization_name}-${var.resource}-${var.environment}"
  location                      = var.location
  resource_group_name           = var.resource_group_name
  tenant_id                     = data.azurerm_client_config.current.tenant_id
  sku_name                      = "standard"
  rbac_authorization_enabled    = true
  purge_protection_enabled      = true
  soft_delete_retention_days    = var.soft_delete_retention_days
  public_network_access_enabled = true
  tags                          = var.tags
}
