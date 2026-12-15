---
domain: monitoring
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
resource_group_name: rg-kdcllc-dbr-mon-prod
working_directory: resources/monitoring
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.monitoring.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/monitor_action_group
  - ../../modules/monitor_log_alert
  - ../../modules/consumption_budget
upstream_domains:
  - observability
---
# Stack decision record: monitoring

One environment, `prod`. There is no dev environment.

An email to the owner when a job run fails, and when the month's spend passes 80% and 100% of $25. The address comes from the `alert_email` pipeline secret and is never committed.

The budget counts these ten resource groups (`rg-kdcllc-dbr-<segment>-prod`, plus the state group):

- id
- obs
- kv
- acr
- st
- oai
- aca
- mon
- web
- `rg-kdcllc-tfstate-prod`
