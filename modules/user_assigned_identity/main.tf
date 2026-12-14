resource "azurerm_user_assigned_identity" "this" {
  name                = "id-${var.organization_name}-${var.resource}-${var.environment}"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}
