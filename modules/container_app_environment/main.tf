resource "azurerm_container_app_environment" "this" {
  name                       = "cae-${var.organization_name}-${var.resource}-${var.environment}"
  location                   = var.location
  resource_group_name        = var.resource_group_name
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = var.log_analytics_workspace_id
  tags                       = var.tags
}
