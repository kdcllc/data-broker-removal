locals {
  scheduled = var.cron_expression != null && var.cron_expression != ""
}

# A job that runs to completion. Manual trigger unless a cron schedule is given.
resource "azurerm_container_app_job" "this" {
  name                         = "caj-${var.organization_name}-${var.resource}-${var.environment}"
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
}
