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
  - openai
---
# Stack decision record: container-apps

One environment, `prod`. There is no dev environment.

Consumption environment with a manual cycle job and, when mail is ready, a manual inbox job. The job mounts the `dbr-data` share at `/data`, pulls `dbr` from the registry with its own identity, and runs `dbr check` until the browser worker lands. `DBR_SENDING_ENABLED` is fixed to `false` here.

The job gets `AZURE_OPENAI_ENDPOINT` (from the openai stack's account) and `AZURE_OPENAI_DEPLOYMENT` (`match`); it calls the model with its identity, since local auth is off.

`mail_secrets_ready` (default false) is passed by the workflow from the GitHub variable `MAIL_SECRETS_READY`, not set in tfvars. While false, no mail secret is referenced and there is no inbox job. When true, the cycle job gets the SMTP settings and a second job, `inbox` (`dbr inbox`, manual unless `inbox_cron_expression` is set), gets the IMAP settings. Both read version-less Key Vault secrets (`dbr-smtp-host` and so on) with the job's identity. The owner adds the secrets first. Sending stays `false` in both jobs.
