variable "container_app_id" {
  description = "Resource ID of the container app that gets the custom domain"
  type        = string
}

variable "container_app_name" {
  description = "Name of that container app"
  type        = string
}

variable "container_app_environment_id" {
  description = "Resource ID of the Container Apps environment the app runs in"
  type        = string
}

variable "dns_zone_name" {
  description = "The existing DNS zone (only read by the caller; never changed here)"
  type        = string
}

variable "dns_zone_resource_group_name" {
  description = "Resource group of the DNS zone"
  type        = string
}

variable "subdomain" {
  description = "Subdomain in the zone; the hostname is <subdomain>.<dns_zone_name>"
  type        = string
}

variable "verification_id" {
  description = "The environment's custom_domain_verification_id, for the asuid TXT record"
  type        = string
}

variable "environment_default_domain" {
  description = "The environment's default domain; the CNAME points to <app name>.<this>"
  type        = string
}

variable "tags" {
  description = "A map of tags to assign (DNS records)"
  type        = map(string)
  default     = {}
}
