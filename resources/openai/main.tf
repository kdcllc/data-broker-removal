module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "oai"
  tags              = var.tags
}

module "cognitive_account" {
  source = "../../modules/cognitive_account"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

module "cognitive_deployment" {
  source = "../../modules/cognitive_deployment"

  name                 = var.deployment_name
  cognitive_account_id = module.cognitive_account.id
  model_name           = var.model_name
  model_version        = var.model_version
  sku_name             = var.deployment_sku_name
  capacity             = var.deployment_capacity
}

# Only the job's identity may call the model, and only on this account.
module "job_calls_model" {
  source = "../../modules/role_assignment"

  scope                = module.cognitive_account.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}
