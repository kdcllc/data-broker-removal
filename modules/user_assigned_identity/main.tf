# id-{organization_name}-{resource}[-{name_segment}]-{environment}
resource "azurerm_user_assigned_identity" "this" {
  name                = join("-", compact(["id", var.organization_name, var.resource, var.name_segment, var.environment]))
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}
