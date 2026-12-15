locals {
  scheduled = var.cron_expression != null && var.cron_expression != ""
}

# A job that runs to completion. Manual trigger unless a cron schedule is given.
# caj-{organization_name}-{resource}[-{name_segment}]-{environment}
resource "azurerm_container_app_job" "this" {
  name                         = join("-", compact(["caj", var.organization_name, var.resource, var.name_segment, var.environment]))
  location                     = var.location
  resource_group_name          = var.resource_group_name
  container_app_environment_id = var.container_app_environment_id
  replica_timeout_in_seconds   = var.replica_timeout_in_seconds
  replica_retry_limit          = var.replica_retry_limit
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [var.identity_id]
  }

  registry {
    server   = var.registry_server
    identity = var.identity_id
  }

  # Key Vault references, read with the job's identity. No secret value is in
  # Terraform state or in the repo.
  dynamic "secret" {
    for_each = var.key_vault_secrets
    content {
      name                = secret.key
      key_vault_secret_id = secret.value
      identity            = var.identity_id
    }
  }

  dynamic "manual_trigger_config" {
    for_each = local.scheduled ? [] : [1]
    content {
      parallelism              = 1
      replica_completion_count = 1
    }
  }

  dynamic "schedule_trigger_config" {
    for_each = local.scheduled ? [1] : []
    content {
      cron_expression          = var.cron_expression
      parallelism              = 1
      replica_completion_count = 1
    }
  }

  template {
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

  # The Image workflow moves the job to each new image by its commit tag, so
  # Terraform sets the image only when it creates the job.
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}
