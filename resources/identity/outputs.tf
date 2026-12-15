output "identity_name" {
  description = "Name of the job identity (for humans and CI logs only)"
  value       = module.user_assigned_identity.name
}

output "web_identity_name" {
  description = "Name of the web UI's identity (for humans and CI logs only)"
  value       = module.web_identity.name
}
