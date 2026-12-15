---
domain: openai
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
resource_group_name: rg-kdcllc-dbr-oai-prod
working_directory: resources/openai
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.openai.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/cognitive_account
  - ../../modules/cognitive_deployment
  - ../../modules/role_assignment
upstream_domains:
  - identity
---
# Stack decision record: openai

One environment, `prod`. There is no dev environment.

An Azure OpenAI account with keys switched off and one small model deployment (`match`, `gpt-5.4-mini`, DataZoneStandard so processing stays in the US, 30 thousand tokens a minute). Only the job's identity holds `Cognitive Services OpenAI User`, scoped to the account; the web UI's identity gets nothing. Public network access stays on because the Consumption job has no fixed address; sign-in is the control.
