output "id" {
  description = "Resource ID of the container app"
  value       = azurerm_container_app.this.id
}

output "name" {
  description = "Name of the container app"
  value       = azurerm_container_app.this.name
}
