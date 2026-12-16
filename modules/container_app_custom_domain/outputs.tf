output "hostname" {
  description = "The custom hostname of the app"
  value       = "${var.subdomain}.${var.dns_zone_name}"
}

output "certificate_id" {
  description = "ID of the managed certificate bound to the hostname"
  value       = azurerm_container_app_environment_managed_certificate.this.id
}
