data "azurerm_resource_group" "this" {
  name = "rg-${var.resource}-${var.environment}"
}

data "azurerm_user_assigned_identity" "this" {
  name                = "id-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}
