data "azurerm_resource_group" "this" {
  name = "rg-${var.resource}-${var.environment}"
}
