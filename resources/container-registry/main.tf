module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "acr"
  tags              = var.tags
}

data "azurerm_client_config" "current" {}

module "container_registry" {
  source = "../../modules/container_registry"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

# The job pulls its image with its own identity.
module "job_pulls_images" {
  source = "../../modules/role_assignment"

  scope                = module.container_registry.id
  role_definition_name = "AcrPull"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}

# The web UI pulls the same image with its own identity.
module "web_pulls_images" {
  source = "../../modules/role_assignment"

  scope                = module.container_registry.id
  role_definition_name = "AcrPull"
  principal_id         = data.azurerm_user_assigned_identity.web.principal_id
}

# The pipeline identity that runs Terraform also pushes the image, so it gets
# AcrPush here. Its object ID comes from the login, never from tfvars.
module "pipeline_pushes_images" {
  source = "../../modules/role_assignment"

  scope                = module.container_registry.id
  role_definition_name = "AcrPush"
  principal_id         = data.azurerm_client_config.current.object_id
  principal_type       = var.pipeline_principal_type
}
