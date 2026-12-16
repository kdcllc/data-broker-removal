data "azurerm_resource_group" "this" {
  name = "rg-${var.resource}-${var.environment}"
}

# The web UI's own identity: AcrPull on the registry, Key Vault Secrets User on its
# three secrets and Key Vault Secrets Officer on the mail vault only (granted by the
# container-registry and key-vaults stacks).
data "azurerm_user_assigned_identity" "web" {
  name                = "id-${var.organization_name}-${var.resource}-web-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

data "azurerm_key_vault" "this" {
  name                = "kv-${var.organization_name}-${var.resource}-app-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# The mail vault, where the Mailbox page saves the mailbox settings (Key Vault
# Secrets Officer on this vault only, granted by the key-vaults stack).
data "azurerm_key_vault" "mail" {
  name                = "kv-${var.organization_name}-${var.resource}-mail-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

data "azurerm_container_registry" "this" {
  name                = "acr${var.organization_name}${var.resource}${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# The job's environment, which this app joins.
data "azurerm_container_app_environment" "this" {
  name                = "cae-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.this.name
}

# The environment's `dbr-data` mount (the job's /data share). Read by name only:
# unlike the storage account, it carries no account key into this state.
data "azurerm_container_app_environment_storage" "data" {
  name                         = "dbr-data"
  container_app_environment_id = data.azurerm_container_app_environment.this.id
}

# The tenant the pipeline signs in to is the tenant of the web UI's app
# registration, so its ID is read here and never written down.
data "azurerm_client_config" "current" {}

# The owner's DNS zone, in its own group. Only read: this stack never creates or
# changes the zone, and adds just the two records of the web UI's hostname.
data "azurerm_dns_zone" "this" {
  name                = var.dns_zone_name
  resource_group_name = var.dns_zone_resource_group_name
}
