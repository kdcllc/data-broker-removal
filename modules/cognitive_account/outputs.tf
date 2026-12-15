output "id" {
  description = "Resource ID of the account"
  value       = azurerm_cognitive_account.this.id
}

output "name" {
  description = "Name of the account"
  value       = azurerm_cognitive_account.this.name
}

output "endpoint" {
  description = "Endpoint of the account"
  value       = azurerm_cognitive_account.this.endpoint
}
