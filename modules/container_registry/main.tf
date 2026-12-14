# Basic SKU, admin user off: pulls and pushes use Entra ID roles only.
resource "azurerm_container_registry" "this" {
  name                = "acr${var.organization_name}${var.resource}${var.environment}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "Basic"
  admin_enabled       = false
  tags                = var.tags
}
