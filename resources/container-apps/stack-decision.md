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
resource_group_layout: single
resource_group_name: rg-dbr-prod
working_directory: resources/container-apps
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.container-apps.prod
module_sources:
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

Consumption environment with a scheduled cycle job and a manual inbox job. The job mounts the `dbr-data` share at `/data`, pulls `dbr` from the registry with its own identity, and runs `dbr scheduled` every 15 minutes (`cron_expression = "*/15 * * * *"`). Each check reads the household's settings file on the share (`/data/state/settings/<household id>.yaml`) and, in this order: reads the inbox when the Run page asked for it (`inbox_requested_at`) or, with the schedule `weekly` or `monthly`, when today's (UTC) inbox read has not happened yet; then runs a cycle when the Run page asked for one (`run_requested_at`) or the schedule is due (7 or 30 days, by UTC date, since the last cycle started). A request is honoured whatever the schedule, `off` included, since the owner asked for it; with `off` and no request the check does nothing. A request older than two hours is dropped with a one-line note. The start times are recorded and the honoured requests cleared before anything runs; if that write fails, nothing runs. Most checks find nothing to do and exit in seconds. A run that takes longer than 15 minutes overlaps the next check, which finds its request already cleared and its start recorded, so it does not repeat the work; the claim is one write under a lock file next to the settings file (an exclusive create, since `flock` is unreliable on the SMB share), and work another check claimed since the first read is dropped. Each step's end time and exit code are recorded after it, and only one inbox read runs at a time per household (its own lock file). The owner changes the schedule on the Run page, so it needs no apply. A cycle visits no broker site: it composes a direct letter for each person and enabled broker. `DBR_SENDING_ENABLED` is fixed to `false` here. It is the Azure key of the two-key send gate (`dbr.gate`): a run sends, or opens a confirmation link, only while it is `true` and the household's own switch (`sending_requested` in the settings file, set on the web UI's Sending page after the letter previews) is on too. Raising it is the owner's decision and a reviewed apply (see `docs/DEPLOY.md`, "The send gate"); the household's switch alone does nothing.

The web UI starts neither job and holds no role on them (see the web stack): the Run page only writes a request into the settings file, and this check picks it up. The inbox job stays manual (`inbox_cron_expression = null`), for a read by hand with `az containerapp job start`. Moving the cycle job from a manual to a schedule trigger makes azurerm replace it (the trigger type forces a new job); nothing else depends on the job's resource ID.

The job gets `AZURE_OPENAI_ENDPOINT` (from the openai stack's account) and `AZURE_OPENAI_DEPLOYMENT` (`match`); it calls the model with its identity, since local auth is off.

Mail settings are not Container Apps secrets. Both jobs get `DBR_MAIL_VAULT_URI` (the address of the mail vault `kv-kdcllc-dbr-mail-prod`, read with a `data` block from the key-vaults stack; an address, not a secret) and `AZURE_CLIENT_ID`, and each run reads the mailbox settings from that vault with the job's identity (Key Vault Secrets User on the mail vault, and Key Vault Secrets Officer on its `dbr-mail-oauth` secret only once `MAIL_OAUTH_READY` is true, so a job can write back a refreshed Outlook.com sign-in token; both granted by the key-vaults stack). A mailbox the owner saves on the web UI's Mailbox page is therefore used by the next run, with no apply and no flag. The cycle step (`dbr run`'s cycle, inside `dbr scheduled`) reads only the `dbr-mail-smtp` document, and only while sending is on; the inbox step (`dbr inbox`, run by the check before the cycle and by the inbox job) reads only `dbr-mail-imap`, never the SMTP document, because it reads untrusted mail. The check reads the inbox first, so the SMTP settings are never fetched while untrusted mail is being read. Both jobs share one identity with a role on the whole mail vault, so that split is kept in code only (`dbr.mail.vault.load_mail_settings`, tested), not by Azure; and an app password, or the one Outlook.com refresh token, can send anyway. The inbox job always exists; until a mailbox is saved it reads nothing and exits cleanly. It used to exist only behind `count`; a `moved` block keeps an inbox job created that way. Sending stays `false` in both jobs.

2026-12-22: both jobs get `DBR_SEARCH_ENABLED` (first `"false"`; raised to `"true"` the same day by the owner in PR #24, a reviewed change applied with the owner's approval; the household's Sightings switch is still the second key) and `DBR_APP_VAULT_URI`, the address of the main vault `kv-kdcllc-dbr-app-prod`, read with a `data` block (an address, not a secret). The job reads one secret there, `dbr-tavily-key`, added by the owner; Terraform creates no secret. The job's role for it is granted by the key-vaults stack.
