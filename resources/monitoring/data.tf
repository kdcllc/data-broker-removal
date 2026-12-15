data "azurerm_subscription" "current" {}

data "azurerm_log_analytics_workspace" "this" {
  name                = "log-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = "rg-${var.organization_name}-${var.resource}-obs-${var.environment}"
}
