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

Consumption environment with a manual cycle job and a manual inbox job. The job mounts the `dbr-data` share at `/data`, pulls `dbr` from the registry with its own identity, and runs `dbr check` until the browser worker lands. `DBR_SENDING_ENABLED` is fixed to `false` here.

The job gets `AZURE_OPENAI_ENDPOINT` (from the openai stack's account) and `AZURE_OPENAI_DEPLOYMENT` (`match`); it calls the model with its identity, since local auth is off.

Mail settings are not Container Apps secrets. Both jobs get `DBR_MAIL_VAULT_URI` (the address of the mail vault `kv-kdcllc-dbr-mail-prod`, read with a `data` block from the key-vaults stack; an address, not a secret) and `AZURE_CLIENT_ID`, and each run reads the mailbox settings from that vault with the job's identity (Key Vault Secrets User on the mail vault, granted by the key-vaults stack). A mailbox the owner saves on the web UI's Mailbox page is therefore used by the next run, with no apply and no flag. The cycle job (`dbr run`) reads only the `dbr-mail-smtp` document, and only while sending is on; the inbox job (`dbr inbox`, manual unless `inbox_cron_expression` is set) reads only `dbr-mail-imap`, never the SMTP document, because it reads untrusted mail. Both jobs share one identity with Key Vault Secrets User on the whole mail vault, so that split is kept in code only (`dbr.mail.vault.load_mail_settings`, tested), not by Azure; and with Gmail both documents hold the same app password anyway. The inbox job always exists; until a mailbox is saved it reads nothing and exits cleanly. It used to exist only behind `count`; a `moved` block keeps an inbox job created that way. Sending stays `false` in both jobs.
