output "login_server" {
  description = "Registry login server (for humans and CI logs only)"
  value       = module.container_registry.login_server
}
