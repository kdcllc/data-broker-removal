# Holds the Azure Files share the job mounts as its data directory. Shared key
# stays on because Container Apps mounts Azure Files with the account key.
resource "azurerm_storage_account" "this" {
  name                             = "st${var.organization_name}${var.resource}${var.environment}"
  location                         = var.location
  resource_group_name              = var.resource_group_name
  account_kind                     = "StorageV2"
  account_tier                     = "Standard"
  account_replication_type         = var.replication_type
  https_traffic_only_enabled       = true
  min_tls_version                  = "TLS1_2"
  allow_nested_items_to_be_public  = false
  cross_tenant_replication_enabled = false
  shared_access_key_enabled        = true
  default_to_oauth_authentication  = true
  tags                             = var.tags

  share_properties {
    retention_policy {
      days = var.share_soft_delete_days
    }
  }
}
