resource "azurerm_consumption_budget_subscription" "this" {
  name            = var.name
  subscription_id = var.subscription_id
  amount          = var.amount
  time_grain      = "Monthly"

  time_period {
    start_date = var.start_date
  }

  filter {
    dimension {
      name   = "ResourceGroupName"
      values = var.resource_group_names
    }
  }

  dynamic "notification" {
    for_each = var.thresholds

    content {
      enabled        = true
      threshold      = notification.value
      threshold_type = var.threshold_type
      operator       = "GreaterThanOrEqualTo"
      contact_groups = var.action_group_ids
    }
  }
}
