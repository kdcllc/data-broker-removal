module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "kv"
  tags              = var.tags
}

module "key_vault" {
  source = "../../modules/key_vault"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

# The job reads secrets (later: the removal mailbox credentials) with its identity.
module "job_reads_secrets" {
  source = "../../modules/role_assignment"

  scope                = module.key_vault.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = data.azurerm_user_assigned_identity.this.principal_id
}
