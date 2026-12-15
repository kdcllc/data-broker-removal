output "ids" {
  description = "Key => resource ID of each role assignment"
  value       = { for key, ra in azurerm_role_assignment.this : key => ra.id }
}
