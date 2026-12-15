# A long-running container app with HTTPS ingress. Scales to zero by default.
# ca-{organization_name}-{resource}[-{name_segment}]-{environment}
#
# The app is always created with internal ingress, so it is never reachable from
# the internet before built-in sign-in is in front of it. modules/container_app_auth
# puts sign-in in place and only then switches ingress to external; Terraform here
# ignores that one attribute so it never switches it back.
resource "azurerm_container_app" "this" {
  name                         = join("-", compact(["ca", var.organization_name, var.resource, var.name_segment, var.environment]))
  resource_group_name          = var.resource_group_name
  container_app_environment_id = var.container_app_environment_id
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [var.identity_id]
  }

  registry {
    server   = var.registry_server
    identity = var.identity_id
  }

  # Key Vault references, read with the app's identity. No secret value is in
  # Terraform state or in the repo.
  dynamic "secret" {
    for_each = var.key_vault_secrets
    content {
      name                = secret.key
      key_vault_secret_id = secret.value
      identity            = var.identity_id
    }
  }

  ingress {
    external_enabled           = false
    allow_insecure_connections = false
    target_port                = var.target_port
    transport                  = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.min_replicas
    max_replicas = var.max_replicas

    container {
      name   = var.container_name
      image  = var.image
      cpu    = var.cpu
      memory = var.memory
      args   = var.args

      dynamic "env" {
        for_each = var.env
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = var.secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }

      dynamic "volume_mounts" {
        for_each = var.volume_storage_name == null ? [] : [1]
        content {
          name = "data"
          path = var.volume_mount_path
        }
      }
    }

    dynamic "volume" {
      for_each = var.volume_storage_name == null ? [] : [1]
      content {
        name         = "data"
        storage_type = "AzureFile"
        storage_name = var.volume_storage_name
      }
    }
  }

  # The Image workflow moves the running app to each new image by its commit tag,
  # so Terraform sets the image only when it creates the app.
  lifecycle {
    ignore_changes = [ingress[0].external_enabled, template[0].container[0].image]
  }
}
