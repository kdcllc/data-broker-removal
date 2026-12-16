data "azurerm_resource_group" "this" {
  name = "rg-${var.resource}-${var.environment}"
}

data "azurerm_subscription" "current" {}

data "azurerm_log_analytics_workspace" "this" {
  name                = "log-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}
