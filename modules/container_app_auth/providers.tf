# azurerm 5.x has no resource for Container Apps built-in authentication, so this
# module uses azapi for Microsoft.App/containerApps/authConfigs.
terraform {
  required_version = ">= 1.9.0, < 2.0.0"
  required_providers {
    azapi = {
      source  = "Azure/azapi"
      version = ">= 2.0.0, < 3.0.0"
    }
  }
}

provider "azapi" {}
