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

Consumption environment with a scheduled cycle job and a manual inbox job. The job mounts the `dbr-data` share at `/data`, pulls `dbr` from the registry with its own identity, and runs `dbr scheduled` every day at 13:00 UTC (`cron_expression = "0 13 * * *"`). That daily check reads the household's settings file on the share (`/data/state/settings/<household id>.yaml`): with the schedule `off`, the default, it does nothing; `weekly` or `monthly`, it reads the inbox and runs a cycle when one is due (7 or 30 days, by UTC date, since the last cycle started), or when the owner asked for one on the Run page within the last hour. The owner changes the schedule on that page, so it needs no apply. The cycle uses the headless browser searcher with the bundled search flows, which stay empty until each broker's flow is verified against its live site with the owner's yes: until then a scheduled cycle visits no broker site and records `no_flow` for each broker. `DBR_SENDING_ENABLED` is fixed to `false` here.

The inbox job stays manual (`inbox_cron_expression = null`): the daily check already reads the inbox, and the Run page's "Read the inbox now" starts this job. Moving the cycle job from a manual to a schedule trigger makes azurerm replace it (the trigger type forces a new job); Azure removes role assignments on a job with it, so the stack that grants a role on the jobs is applied again after this one.

The job gets `AZURE_OPENAI_ENDPOINT` (from the openai stack's account) and `AZURE_OPENAI_DEPLOYMENT` (`match`); it calls the model with its identity, since local auth is off.

Mail settings are not Container Apps secrets. Both jobs get `DBR_MAIL_VAULT_URI` (the address of the mail vault `kv-kdcllc-dbr-mail-prod`, read with a `data` block from the key-vaults stack; an address, not a secret) and `AZURE_CLIENT_ID`, and each run reads the mailbox settings from that vault with the job's identity (Key Vault Secrets User on the mail vault, granted by the key-vaults stack). A mailbox the owner saves on the web UI's Mailbox page is therefore used by the next run, with no apply and no flag. The cycle step (`dbr run`'s cycle, inside `dbr scheduled`) reads only the `dbr-mail-smtp` document, and only while sending is on; the inbox step (`dbr inbox`, run by the daily check before the cycle and by the inbox job) reads only `dbr-mail-imap`, never the SMTP document, because it reads untrusted mail. The daily check reads the inbox first, so the SMTP settings are never fetched while untrusted mail is being read. Both jobs share one identity with Key Vault Secrets User on the whole mail vault, so that split is kept in code only (`dbr.mail.vault.load_mail_settings`, tested), not by Azure; and with Gmail both documents hold the same app password anyway. The inbox job always exists; until a mailbox is saved it reads nothing and exits cleanly. It used to exist only behind `count`; a `moved` block keeps an inbox job created that way. Sending stays `false` in both jobs.
