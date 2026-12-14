---
domain: key-vaults
resource: dbr
environments:
  - prod
region: eastus
location: eastus
subscription_id: "from the AZURE_SUBSCRIPTION_ID secret of the prod GitHub environment; never committed"
region_in_path: false
region_in_name: false
region_in_key: false
resource_group_layout: per-type
resource_group_name: rg-kdcllc-dbr-kv-prod
working_directory: resources/key-vaults
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.key-vaults.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/key_vault
  - ../../modules/role_assignment
upstream_domains:
  - identity
---
# Stack decision record: key-vaults

One environment (`prod`) because the agent serves one household first. A `dev`
environment is one more `envs/dev.tfvars` file and a GitHub environment.

RBAC-only vault with purge protection. Holds future secrets such as the removal mailbox credentials; the household file stays on the file share, not here. Whoever adds secrets needs the Key Vault Secrets Officer role on this vault, granted by hand.
