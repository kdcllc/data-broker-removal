resource "azurerm_monitor_scheduled_query_rules_alert_v2" "this" {
  name                    = var.name
  location                = var.location
  resource_group_name     = var.resource_group_name
  description             = var.description
  scopes                  = [var.workspace_id]
  severity                = var.severity
  evaluation_frequency    = var.evaluation_frequency
  window_duration         = var.window_duration
  auto_mitigation_enabled = var.auto_mitigation_enabled
  skip_query_validation   = var.skip_query_validation
  tags                    = var.tags

  criteria {
    query                   = var.query
    time_aggregation_method = "Count"
    operator                = "GreaterThan"
    threshold               = var.threshold

    failing_periods {
      minimum_failing_periods_to_trigger_alert = 1
      number_of_evaluation_periods             = 1
    }
  }

  action {
    action_groups = var.action_group_ids
  }
}
