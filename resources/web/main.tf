module "resource_group" {
  source = "../../modules/resource_group"

  organization_name = var.organization_name
  resource          = var.resource
  environment       = var.environment
  location          = var.location
  name_segment      = "web"
  tags              = var.tags
}

# The owner's web UI: the job's image, `dbr web`, behind Entra sign-in. It never
# sends, searches, opens links, starts a job or changes the send gate. It writes the
# household file and the household's settings file (the schedule and the Run page's
# requests, which the cycle job's 15-minute check honours) on the same share and, on
# the Mailbox page, the mailbox settings to the mail vault (with its own identity). Its
# identity holds no Azure management role on the jobs. Scales to zero when nobody is
# looking.
#
# Order of creation, so it is never public without sign-in:
#   1. the app, with internal ingress (modules/container_app);
#   2. built-in authentication in front of it (modules/container_app_auth);
#   3. only then its ingress switched to external (same module, after step 2).
locals {
  web_secret_names = {
    "web-secret"                               = var.web_secret_kv_name
    "web-allowed-principal-ids"                = var.web_allowed_principal_ids_kv_name
    "microsoft-provider-authentication-secret" = var.web_auth_client_secret_kv_name
  }
}

module "web_app" {
  source = "../../modules/container_app"

  organization_name   = var.organization_name
  resource            = var.resource
  environment         = var.environment
  name_segment        = "web"
  resource_group_name = module.resource_group.resource_group.name
  tags                = var.tags

  container_app_environment_id = data.azurerm_container_app_environment.this.id
  identity_id                  = data.azurerm_user_assigned_identity.web.id
  registry_server              = data.azurerm_container_registry.this.login_server
  image                        = "${data.azurerm_container_registry.this.login_server}/dbr:${var.image_tag}"
  # `dbr web` binds 127.0.0.1 unless told otherwise; in the container it must
  # listen on all interfaces for the ingress to reach it.
  args                = ["web", "--host", "0.0.0.0"]
  cpu                 = 0.25
  memory              = "0.5Gi"
  target_port         = 8000
  min_replicas        = 0
  max_replicas        = 1
  volume_storage_name = data.azurerm_container_app_environment_storage.data.name
  volume_mount_path   = "/data"

  # Version-less references, read with the app's own identity: a new secret
  # version takes effect when the app restarts or next scales up from zero.
  key_vault_secrets = {
    for name, kv_name in local.web_secret_names :
    name => "${data.azurerm_key_vault.this.vault_uri}secrets/${kv_name}"
  }
  secret_env = {
    DBR_WEB_SECRET                = "web-secret"
    DBR_WEB_ALLOWED_PRINCIPAL_IDS = "web-allowed-principal-ids"
  }

  # Shown read-only in the UI; keep it equal to the job's. Sending stays off here.
  # DBR_MAIL_VAULT_URI is the mail vault's address (not a secret); AZURE_CLIENT_ID
  # names the app's own identity, which signs in to it.
  env = {
    DBR_DATA_DIR        = "/data/state"
    DBR_HOUSEHOLD_FILE  = "/data/household.yaml"
    DBR_SENDING_ENABLED = "false"
    DBR_WEB_AUTH        = "entra"
    DBR_MAIL_VAULT_URI  = data.azurerm_key_vault.mail.vault_uri
    AZURE_CLIENT_ID     = data.azurerm_user_assigned_identity.web.client_id
  }
}

module "web_auth" {
  source = "../../modules/container_app_auth"

  container_app_id              = module.web_app.id
  client_id                     = var.web_auth_client_id
  tenant_id                     = data.azurerm_client_config.current.tenant_id
  client_secret_setting_name    = "microsoft-provider-authentication-secret"
  unauthenticated_client_action = "RedirectToLoginPage"
}
