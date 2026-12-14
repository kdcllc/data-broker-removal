output "name" {
  description = "Name of the environment storage, used as a job volume's storage_name"
  value       = azurerm_container_app_environment_storage.this.name
}
