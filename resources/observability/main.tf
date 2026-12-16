module "log_analytics_workspace" {
  source = "../../modules/log_analytics_workspace"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
  tags                = var.tags

  retention_in_days = var.log_retention_in_days
  daily_quota_gb    = var.log_daily_quota_gb
}
