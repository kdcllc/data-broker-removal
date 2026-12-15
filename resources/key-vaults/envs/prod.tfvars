# Stack: resources/key-vaults/envs/prod.tfvars
# `resource` is the workload and is the same in every domain stack, which is
# what lets other stacks rebuild these names in their data.tf.
# No subscription, tenant or principal IDs belong here: they come from the
# pipeline's OIDC secrets.

organization_name = "kdcllc"
resource          = "dbr"
environment       = "prod"
location          = "eastus"

# The web UI's identity reads its three secrets only once they exist. Set to true
# after adding them (docs/DEPLOY.md, Web UI, step 3), then apply this stack and
# only then the web stack.
web_secrets_ready = false

tags = {
  managed_by = "terraform"
  workload   = "data-broker-removal"
}
