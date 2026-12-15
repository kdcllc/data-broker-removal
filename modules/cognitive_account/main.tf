# Azure OpenAI account reachable only with Entra tokens: keys are switched off.
# Public network access stays on because the Consumption job has no fixed
# address; sign-in and the role assignment are the control.
resource "azurerm_cognitive_account" "this" {
  name                  = "oai-${var.organization_name}-${var.resource}-${var.environment}"
  location              = var.location
  resource_group_name   = var.resource_group_name
  kind                  = "OpenAI"
  sku_name              = "S0"
  custom_subdomain_name = "oai-${var.organization_name}-${var.resource}-${var.environment}"

  local_auth_enabled            = false
  public_network_access_enabled = true

  tags = var.tags
}
