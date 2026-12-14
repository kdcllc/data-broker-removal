module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "obs"
  tags              = var.tags
}

module "log_analytics_workspace" {
  source = "../../modules/log_analytics_workspace"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags

  retention_in_days = var.log_retention_in_days
  daily_quota_gb    = var.log_daily_quota_gb
}
