# One built-in role for one principal at each of several scopes, for example
# Key Vault Secrets User on single secrets (<vault id>/secrets/<name>). Keyed by a
# fixed name, so the keys are known at plan time; an empty map assigns nothing. (modules/role_assignment is the one-scope form; it holds a
# provider block, so it cannot be repeated with for_each.)
resource "azurerm_role_assignment" "this" {
  for_each = var.scopes

  scope                = each.value
  role_definition_name = var.role_definition_name
  principal_id         = var.principal_id
  principal_type       = var.principal_type
}
