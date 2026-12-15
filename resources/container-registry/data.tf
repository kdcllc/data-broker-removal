locals {
  upstream_rg = {
    "identity" = "rg-${var.organization_name}-${var.resource}-id-${var.environment}"
  }
}

data "azurerm_user_assigned_identity" "this" {
  name                = "id-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["identity"]
}

data "azurerm_user_assigned_identity" "web" {
  name                = "id-${var.organization_name}-${var.resource}-web-${var.environment}"
  resource_group_name = local.upstream_rg["identity"]
}
