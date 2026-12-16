terraform {
  required_version = ">= 1.9.0, < 2.0.0"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = ">= 5.0.0, < 6.0.0"
    }
    # Only for the web UI's built-in authentication (authConfigs), the ingress
    # switch that follows it and the certificate binding on its custom domain,
    # which azurerm 5.x has no resources for.
    azapi = {
      source  = "Azure/azapi"
      version = ">= 2.0.0, < 3.0.0"
    }
  }
}

provider "azurerm" {
  features {}

  resource_provider_registrations = "legacy"
}

provider "azapi" {}
