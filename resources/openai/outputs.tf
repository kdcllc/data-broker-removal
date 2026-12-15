output "endpoint" {
  description = "Account endpoint (for humans and CI logs only)"
  value       = module.cognitive_account.endpoint
}

output "deployment_name" {
  description = "Name of the model deployment"
  value       = module.cognitive_deployment.name
}
