output "id" {
  description = "Resource ID of the action group"
  value       = azurerm_monitor_action_group.this.id
}

output "name" {
  description = "Name of the action group"
  value       = azurerm_monitor_action_group.this.name
}
