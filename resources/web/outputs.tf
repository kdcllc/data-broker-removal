output "web_url" {
  description = "Address of the owner's web UI (sign-in required)"
  value       = "https://${var.web_subdomain}.${var.dns_zone_name}"
}

output "web_auth_redirect_uri" {
  description = "Redirect URI to add to the Entra app registration"
  value       = "https://${var.web_subdomain}.${var.dns_zone_name}/.auth/login/aad/callback"
}
