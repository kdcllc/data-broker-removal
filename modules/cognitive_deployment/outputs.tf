output "id" {
  description = "Resource ID of the deployment"
  value       = azurerm_cognitive_deployment.this.id
}

output "name" {
  description = "Name of the deployment"
  value       = azurerm_cognitive_deployment.this.name
}
