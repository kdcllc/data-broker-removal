output "id" {
  description = "Resource ID of the auth config"
  value       = azapi_resource.this.id
}

output "external_ingress_id" {
  description = "ID of the switch that opens the app's ingress (set only after sign-in)"
  value       = azapi_resource_action.external_ingress.id
}
