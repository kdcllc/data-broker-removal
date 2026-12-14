---
domain: container-apps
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
resource_group_name: rg-kdcllc-dbr-aca-prod
working_directory: resources/container-apps
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.container-apps.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/container_app_environment
  - ../../modules/container_app_environment_storage
  - ../../modules/container_app_job
upstream_domains:
  - identity
  - observability
  - key-vaults
  - container-registry
  - storage
---
# Stack decision record: container-apps

One environment (`prod`) because the agent serves one household first. A `dev`
environment is one more `envs/dev.tfvars` file and a GitHub environment.

Consumption environment with one manual job. The job mounts the `dbr-data` share at `/data`, pulls `dbr` from the registry with its own identity, and runs `dbr check` until the browser worker lands. `DBR_SENDING_ENABLED` is fixed to `false` here.
