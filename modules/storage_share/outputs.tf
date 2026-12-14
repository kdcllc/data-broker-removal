output "id" {
  description = "Resource ID of the share"
  value       = azurerm_storage_share.this.id
}

output "name" {
  description = "Name of the share"
  value       = azurerm_storage_share.this.name
}
