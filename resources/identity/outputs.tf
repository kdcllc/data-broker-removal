output "identity_name" {
  description = "Name of the job identity (for humans and CI logs only)"
  value       = module.user_assigned_identity.name
}
