# Built from the environment's domain: the app's own fqdn in state is the internal
# one it was created with, until the next refresh.
output "web_url" {
  description = "Address of the owner's web UI (sign-in required)"
  value       = "https://${module.web_app.name}.${data.azurerm_container_app_environment.this.default_domain}"
}

output "web_auth_redirect_uri" {
  description = "Redirect URI to add to the Entra app registration"
  value       = "https://${module.web_app.name}.${data.azurerm_container_app_environment.this.default_domain}/.auth/login/aad/callback"
}
