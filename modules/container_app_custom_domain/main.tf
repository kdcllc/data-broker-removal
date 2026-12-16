# A custom domain on one container app, with a free Azure managed certificate.
# Order matters: Azure checks the DNS records before it accepts the domain, and
# issues the certificate (CNAME validation) only for a domain the app already has.
locals {
  hostname = "${var.subdomain}.${var.dns_zone_name}"
}

# Proves the zone's owner controls the hostname: asuid.<subdomain> holds the
# environment's verification ID.
resource "azurerm_dns_txt_record" "verification" {
  name                = "asuid.${var.subdomain}"
  zone_name           = var.dns_zone_name
  resource_group_name = var.dns_zone_resource_group_name
  ttl                 = 300
  tags                = var.tags

  record {
    value = var.verification_id
  }
}

# The hostname points to the app's external address. A CNAME on a name overrides
# any wildcard record in the zone. Azure renews the certificate while it stays.
resource "azurerm_dns_cname_record" "this" {
  name                = var.subdomain
  zone_name           = var.dns_zone_name
  resource_group_name = var.dns_zone_resource_group_name
  ttl                 = 300
  record              = "${var.container_app_name}.${var.environment_default_domain}"
  tags                = var.tags
}

# The domain, with no certificate yet: the certificate needs the domain first.
# The binding is sent below, so Terraform ignores what Azure reports for it.
resource "azurerm_container_app_custom_domain" "this" {
  name             = local.hostname
  container_app_id = var.container_app_id

  lifecycle {
    ignore_changes = [certificate_binding_type, container_app_environment_certificate_id]
  }

  depends_on = [
    azurerm_dns_txt_record.verification,
    azurerm_dns_cname_record.this,
  ]
}

resource "azurerm_container_app_environment_managed_certificate" "this" {
  name                         = replace(local.hostname, ".", "-")
  container_app_environment_id = var.container_app_environment_id
  subject_name                 = local.hostname
  domain_control_validation    = "CNAME"
  tags                         = var.tags

  timeouts {
    create = "60m"
  }

  depends_on = [azurerm_container_app_custom_domain.this]
}

# Binds the certificate to the hostname. A PATCH action sends only this one
# property, so nothing else of the app passes through the request or the state.
# It runs on apply only, after the certificate. It is sent again only when its
# body changes.
resource "azapi_resource_action" "bind_certificate" {
  type        = "Microsoft.App/containerApps@2024-03-01"
  resource_id = var.container_app_id
  method      = "PATCH"
  when        = "apply"

  body = {
    properties = {
      configuration = {
        ingress = {
          customDomains = [
            {
              name          = local.hostname
              bindingType   = "SniEnabled"
              certificateId = azurerm_container_app_environment_managed_certificate.this.id
            }
          ]
        }
      }
    }
  }

  depends_on = [azurerm_container_app_environment_managed_certificate.this]
}

# Azure refuses to delete a certificate that is in use. On destroy the binding is
# turned off first (this action depends on the certificate, so it runs first),
# and only then are the certificate and the domain deleted. It does nothing on apply.
resource "azapi_resource_action" "unbind_before_certificate_goes" {
  type        = "Microsoft.App/containerApps@2024-03-01"
  resource_id = var.container_app_id
  method      = "PATCH"
  when        = "destroy"

  body = {
    properties = {
      configuration = {
        ingress = {
          customDomains = [
            {
              name        = local.hostname
              bindingType = "Disabled"
            }
          ]
        }
      }
    }
  }

  depends_on = [azurerm_container_app_environment_managed_certificate.this]
}
