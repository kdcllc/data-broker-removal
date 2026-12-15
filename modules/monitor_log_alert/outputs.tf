output "id" {
  description = "Resource ID of the alert rule"
  value       = azurerm_monitor_scheduled_query_rules_alert_v2.this.id
}

output "name" {
  description = "Name of the alert rule"
  value       = azurerm_monitor_scheduled_query_rules_alert_v2.this.name
}
