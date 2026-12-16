# Resource-group module: rg-{resource}-{environment}. One group holds every stack of
# the app, so prod is rg-dbr-prod.
resource "azurerm_resource_group" "this" {
  name     = "rg-${var.resource}-${var.environment}"
  location = var.location
  tags     = var.tags
}
