resource "azurerm_cognitive_deployment" "this" {
  name                   = var.name
  cognitive_account_id   = var.cognitive_account_id
  version_upgrade_option = var.version_upgrade_option

  model {
    format  = "OpenAI"
    name    = var.model_name
    version = var.model_version
  }

  sku {
    name     = var.sku_name
    capacity = var.capacity
  }
}
