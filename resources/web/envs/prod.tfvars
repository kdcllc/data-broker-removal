# Stack: resources/web/envs/prod.tfvars
# `resource` is the workload and is the same in every domain stack, which is
# what lets other stacks rebuild these names in their data.tf.
# No subscription, tenant, client or principal IDs belong here: they come from
# the pipeline's OIDC secrets and the WEB_AUTH_CLIENT_ID environment variable.

organization_name = "kdcllc"
resource          = "dbr"
environment       = "prod"
location          = "eastus"

dns_zone_name                = "moedim.dev"
dns_zone_resource_group_name = "moedim-rg"
web_subdomain                = "dbr"

tags = {
  managed_by = "terraform"
  workload   = "data-broker-removal"
}
