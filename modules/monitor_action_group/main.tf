resource "azurerm_monitor_action_group" "this" {
  name                = "ag-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = var.resource_group_name
  short_name          = var.short_name
  tags                = var.tags

  email_receiver {
    name                    = "owner"
    email_address           = var.email_address
    use_common_alert_schema = true
  }
}
