---
domain: identity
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
resource_group_name: rg-kdcllc-dbr-id-prod
working_directory: resources/identity
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.identity.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/user_assigned_identity
upstream_domains: []
---
# Stack decision record: identity

One environment (`prod`) because the agent serves one household first. A `dev`
environment is one more `envs/dev.tfvars` file and a GitHub environment.

The job's user-assigned identity. Its roles are granted by the stacks that own each target (registry pull, Key Vault secrets), so this stack needs no upstream reads.
