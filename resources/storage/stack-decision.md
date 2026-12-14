---
domain: storage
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
resource_group_name: rg-kdcllc-dbr-st-prod
working_directory: resources/storage
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.storage.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/storage_account
  - ../../modules/storage_share
upstream_domains: []
---
# Stack decision record: storage

One environment (`prod`) because the agent serves one household first. A `dev`
environment is one more `envs/dev.tfvars` file and a GitHub environment.

The `dbr-data` Azure Files share is the job's `/data` directory. The owner uploads `household.yaml` to it by hand; it never goes through git or the pipeline.
