---
domain: observability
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
resource_group_name: rg-kdcllc-dbr-obs-prod
working_directory: resources/observability
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.observability.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/log_analytics_workspace
upstream_domains: []
---
# Stack decision record: observability

One environment (`prod`) because the agent serves one household first. A `dev`
environment is one more `envs/dev.tfvars` file and a GitHub environment.

Logs for the Container Apps environment. A daily cap keeps the bill small. The agent logs ids and counts only, never names.
