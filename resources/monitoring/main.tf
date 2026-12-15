locals {
  # Segments of this app's resource groups, plus the shared state group.
  rg_segments = ["id", "obs", "kv", "acr", "st", "oai", "aca", "mon", "web"]
  budget_resource_groups = concat(
    [for s in local.rg_segments : "rg-${var.organization_name}-${var.resource}-${s}-${var.environment}"],
    ["rg-${var.organization_name}-tfstate-${var.environment}"],
  )

  job_prefix = "caj-${var.organization_name}-${var.resource}"

  # Checked live after deployment: the table and its columns appear only once
  # the environment has written logs, so every name is looked up leniently and
  # an empty datatable leg keeps the union valid while the table is missing.
  # Only the two failure reasons match: successful runs also log
  # ContainerTerminated, and pull retries log "Failed".
  failed_job_query = <<-QUERY
    union isfuzzy=true (datatable(TimeGenerated:datetime)[]), ContainerAppSystemLogs_CL
    | extend job = tostring(column_ifexists("JobName_s", "")),
             reason = tostring(column_ifexists("Reason_s", "")),
             msg = tostring(column_ifexists("Log_s", ""))
    | where job startswith "${local.job_prefix}"
    | where reason in ("BackoffLimitExceeded", "DeadlineExceeded")
        or msg has_any ("BackoffLimitExceeded", "DeadlineExceeded")
  QUERY
}

module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "mon"
  tags              = var.tags
}

module "action_group" {
  source = "../../modules/monitor_action_group"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  resource_group_name = module.resource_group.resource_group.name
  email_address       = var.alert_email
  tags                = var.tags
}

module "failed_job_alert" {
  source = "../../modules/monitor_log_alert"

  name                = "alert-${var.organization_name}-${var.resource}-job-failed-${var.environment}"
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  workspace_id        = data.azurerm_log_analytics_workspace.this.id
  description         = "A job run of this app failed"
  query               = local.failed_job_query
  action_group_ids    = [module.action_group.id]
  tags                = var.tags
}

module "budget" {
  source = "../../modules/consumption_budget"

  name                 = "budget-${var.organization_name}-${var.resource}-${var.environment}"
  subscription_id      = data.azurerm_subscription.current.id
  amount               = var.budget_amount
  start_date           = var.budget_start_date
  resource_group_names = local.budget_resource_groups
  action_group_ids     = [module.action_group.id]
}
