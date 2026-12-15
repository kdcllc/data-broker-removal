locals {
  upstream_rg = {
    "identity"           = "rg-${var.organization_name}-${var.resource}-id-${var.environment}"
    "key-vaults"         = "rg-${var.organization_name}-${var.resource}-kv-${var.environment}"
    "container-registry" = "rg-${var.organization_name}-${var.resource}-acr-${var.environment}"
    "container-apps"     = "rg-${var.organization_name}-${var.resource}-aca-${var.environment}"
  }
}

# The web UI's own identity: AcrPull on the registry, Key Vault Secrets User on its
# three secrets and Key Vault Secrets Officer on the mail vault only (granted by the
# container-registry and key-vaults stacks).
data "azurerm_user_assigned_identity" "web" {
  name                = "id-${var.organization_name}-${var.resource}-web-${var.environment}"
  resource_group_name = local.upstream_rg["identity"]
}

data "azurerm_key_vault" "this" {
  name                = "kv-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["key-vaults"]
}

# The mail vault, where the Mailbox page saves the mailbox settings (Key Vault
# Secrets Officer on this vault only, granted by the key-vaults stack).
data "azurerm_key_vault" "mail" {
  name                = "kv-${var.organization_name}-${var.resource}-mail-${var.environment}"
  resource_group_name = local.upstream_rg["key-vaults"]
}

data "azurerm_container_registry" "this" {
  name                = "acr${var.organization_name}${var.resource}${var.environment}"
  resource_group_name = local.upstream_rg["container-registry"]
}

# The job's environment, which this app joins.
data "azurerm_container_app_environment" "this" {
  name                = "cae-${var.organization_name}-${var.resource}-${var.environment}"
  resource_group_name = local.upstream_rg["container-apps"]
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

# The two jobs the Run page may start, looked up by name in the Container Apps stack's
# resource group (azurerm has no data source for a job). Their resource IDs are passed
# to the app at apply time, so the subscription ID they hold is never written in the
# repo. Apply Terraform Container Apps first: an empty lookup fails the plan.
data "azurerm_resources" "cycle_job" {
  type                = "Microsoft.App/jobs"
  resource_group_name = local.upstream_rg["container-apps"]
  name                = "caj-${var.organization_name}-${var.resource}-${var.environment}"

  lifecycle {
    postcondition {
      condition     = length(self.resources) == 1
      error_message = "The cycle job was not found: apply Terraform Container Apps first."
    }
  }
}

data "azurerm_resources" "inbox_job" {
  type                = "Microsoft.App/jobs"
  resource_group_name = local.upstream_rg["container-apps"]
  name                = "caj-${var.organization_name}-${var.resource}-inbox-${var.environment}"

  lifecycle {
    postcondition {
      condition     = length(self.resources) == 1
      error_message = "The inbox job was not found: apply Terraform Container Apps first."
    }
  }
}
