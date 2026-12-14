module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "st"
  tags              = var.tags
}

module "storage_account" {
  source = "../../modules/storage_account"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  location            = var.location
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags
}

# The job's data directory: household file, evidence log and checkpoints.
# It holds personal data, so it is private, HTTPS-only and encrypted at rest.
module "data_share" {
  source = "../../modules/storage_share"

  name               = "dbr-data"
  storage_account_id = module.storage_account.id
  quota_gb           = var.data_share_quota_gb
}
