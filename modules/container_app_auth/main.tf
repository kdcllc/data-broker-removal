# Built-in authentication (Entra ID) in front of one container app, then its
# ingress switched to external (see the end of this file). With the
# platform on and anonymous access off, every request is signed in before it
# reaches the container; the platform adds X-MS-CLIENT-PRINCIPAL-ID and strips
# any X-MS-* header a client sends. The app's own allow-list decides who gets in.
resource "azapi_resource" "this" {
  type      = "Microsoft.App/containerApps/authConfigs@2024-03-01"
  name      = "current"
  parent_id = var.container_app_id

  body = {
    properties = {
      platform = {
        enabled = true
      }
      globalValidation = {
        # Anyone not signed in is sent to sign in (or gets 401): never let through.
        unauthenticatedClientAction = var.unauthenticated_client_action
        redirectToProvider          = "azureactivedirectory"
      }
      httpSettings = {
        requireHttps = true
      }
      identityProviders = {
        azureActiveDirectory = {
          enabled = true
          registration = {
            clientId                = var.client_id
            clientSecretSettingName = var.client_secret_setting_name
            openIdIssuer            = "https://login.microsoftonline.com/${var.tenant_id}/v2.0"
          }
          validation = {
            allowedAudiences = ["api://${var.client_id}", var.client_id]
          }
        }
      }
      login = {
        preserveUrlFragmentsForLogins = false
        # Built-in sign-in refuses a cookie-signed POST (an empty 403, before the
        # container) when the browser's Origin is not listed here: the platform knows
        # the app by its default hostname, so a custom domain must be named for its
        # forms to post. Only the app's own https address belongs here.
        allowedExternalRedirectUrls = var.allowed_external_redirect_urls
      }
    }
  }
}

# Only once sign-in is in place is the app opened to the internet. The container
# app is created with internal ingress (modules/container_app), so there is no
# moment when it is reachable without sign-in. A PATCH action sends only this one
# property: it never reads the app and writes the whole of it back, so nothing
# else of the app (its secrets are Key Vault references) passes through the
# request or the state. It runs on apply only, after the auth config.
resource "azapi_resource_action" "external_ingress" {
  type        = "Microsoft.App/containerApps@2024-03-01"
  resource_id = var.container_app_id
  method      = "PATCH"
  when        = "apply"

  body = {
    properties = {
      configuration = {
        ingress = {
          external = true
        }
      }
    }
  }

  depends_on = [azapi_resource.this]
}

# The same window on the way out: on destroy, ingress goes back to internal
# before sign-in is removed (this action depends on the auth config, so it runs
# first), and only then are the auth config and the app deleted. It does nothing
# on apply.
resource "azapi_resource_action" "internal_before_sign_in_goes" {
  type        = "Microsoft.App/containerApps@2024-03-01"
  resource_id = var.container_app_id
  method      = "PATCH"
  when        = "destroy"

  body = {
    properties = {
      configuration = {
        ingress = {
          external = false
        }
      }
    }
  }

  depends_on = [azapi_resource.this]
}
