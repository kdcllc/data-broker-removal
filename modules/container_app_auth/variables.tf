variable "container_app_id" {
  description = "Resource ID of the container app to put sign-in in front of"
  type        = string
}

variable "client_id" {
  description = "Application (client) ID of the Entra app registration. Never committed."
  type        = string
}

variable "tenant_id" {
  description = "Entra tenant the app registration lives in. Never committed."
  type        = string
}

variable "client_secret_setting_name" {
  description = "Name of the container app secret that holds the registration's client secret"
  type        = string
  default     = "microsoft-provider-authentication-secret"
}

variable "unauthenticated_client_action" {
  description = "What a request that is not signed in gets: RedirectToLoginPage or Return401"
  type        = string
  default     = "RedirectToLoginPage"

  validation {
    condition     = contains(["RedirectToLoginPage", "Return401"], var.unauthenticated_client_action)
    error_message = "Use RedirectToLoginPage or Return401; anonymous access is never allowed."
  }
}

variable "allowed_external_redirect_urls" {
  description = "The app's own https origins (its custom domain), so signed-in form posts from them pass built-in sign-in's cross-site check"
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for u in var.allowed_external_redirect_urls : can(regex("^https://[a-z0-9.-]+$", u))])
    error_message = "Each entry is an https origin with no path, such as https://dbr.example.test."
  }
}
