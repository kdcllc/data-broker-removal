# This stack owns the app's only resource group. The other stacks read it with a
# data block, so identity is applied first and destroyed last.
module "resource_group" {
  source = "../../modules/resource_group"

  resource    = var.resource
  environment = var.environment
  location    = var.location
  tags        = var.tags
}

module "user_assigned_identity" {
  source = "../../modules/user_assigned_identity"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

# The owner's web UI has its own identity: it may pull the image, read its own three
# Key Vault secrets and write the mailbox settings in the mail vault, nothing the job
# can (granted by the registry and vault stacks, which own those targets).
module "web_identity" {
  source = "../../modules/user_assigned_identity"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  name_segment        = "web"
  tags                = var.tags
}
