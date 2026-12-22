---
domain: key-vaults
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
working_directory: resources/key-vaults
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.key-vaults.prod
module_sources:
  - ../../modules/key_vault
  - ../../modules/role_assignment
  - ../../modules/role_assignments
upstream_domains:
  - identity
---
# Stack decision record: key-vaults

One environment, `prod`. There is no dev environment.

Two RBAC-only vaults with purge protection, both from `modules/key_vault`:

- `kv-kdcllc-dbr-app-prod` (`name_segment = "app"`, 22 of Key Vault's 24 characters), the main vault. It has a new name because purge protection holds the old name, `kv-kdcllc-dbr-prod`, for 30 days after deletion. It holds the web UI's three secrets and anything else the owner adds by hand (whoever adds secrets needs Key Vault Secrets Officer on it, granted by hand). The household file stays on the file share, not here.
- `kv-kdcllc-dbr-mail-prod` (`name_segment = "mail"`, 23 of Key Vault's 24 characters; the module checks the length), the mail vault: only the broker mailbox's settings, each a JSON document written in one call: `dbr-mail-smtp` (host, port, username, password) and `dbr-mail-imap` (host, port, username, password, authserv_id, folder) for a mailbox with a password; for an Outlook.com mailbox, which signs in with Microsoft (OAuth2), `dbr-mail-oauth` (client_id, sign_in, refresh_token, authority, saved_at) and the two side documents with `"auth": "oauth"` and no password. The web UI's Mailbox page writes them after a connection check; the jobs read them at run time and may write back a refreshed `dbr-mail-oauth`. Disconnecting Outlook.com (the Mailbox page's Disconnect Outlook, or saving a password mailbox over it) overwrites `dbr-mail-oauth` with `{"disconnected": true, "authority", "saved_at"}`, which holds no refresh token. Terraform creates the vault and its roles and never a secret (no `azurerm_key_vault_secret` anywhere), so no mail value is ever in Terraform state.

On the mail vault, the web UI's identity holds **Key Vault Secrets Officer** (the smallest built-in role that can set a secret; it also reads them, which the connection check needs when the password is left blank, and its `Microsoft.KeyVault/vaults/secrets/*` data actions include `secrets/recover/action`, which the page uses when a deleted copy of a secret still holds the name), at the vault's scope. The job's identity holds Key Vault Secrets User at the vault's scope (`job_reads_mail_secrets`, unchanged, so the deployed assignment stays) and Key Vault Secrets Officer on the one secret `dbr-mail-oauth` only (`job_writes_mail_oauth`, scope `<mail vault id>/secrets/dbr-mail-oauth`). The job needs that write because Microsoft may rotate an Outlook.com refresh token each time a job exchanges it for an access token: the job writes the new one back to `dbr-mail-oauth` (`dbr.mail.oauth.TokenProvider`, only while the vault still holds the token the job read, so an older run never replaces a newer sign-in), and Secrets User cannot set a secret. The job cannot change `dbr-mail-smtp` or `dbr-mail-imap`, so a compromised job cannot redirect the broker mailbox's servers. A role assignment needs its scope to exist, so this grant is behind `mail_oauth_ready` (default false; the workflow passes it from the GitHub variable `MAIL_OAUTH_READY`, which `scripts/setup-azure.sh` creates as false and the owner sets to true after the first Outlook.com sign-in on the Mailbox page has created the secret, then re-runs this stack). Until then a job's write-back fails, is printed by the error's class only, and the run goes on with the access token it has. Disconnecting Outlook.com overwrites the secret (it is never deleted), so the grant's scope stays valid.

Both jobs (`dbr run` and `dbr inbox`) run as the one job identity, so its Secrets User role on the mail vault lets the inbox job's identity read `dbr-mail-smtp` as well as `dbr-mail-imap`. The inbox job reads only `dbr-mail-imap`, but that split is enforced in code only (`dbr.mail.vault.load_mail_settings`, tested), not by RBAC; and with one app password, or one Outlook.com refresh token (valid for both SMTP.Send and IMAP), the inbox job's own secrets can send anyway. A second identity, or per-secret scopes, would make it a real boundary; neither is done here. The web UI's identity has no role on the main vault as a whole. The pipeline may grant Secrets Officer because `scripts/setup-azure.sh` lists it among the roles its RBAC administrator condition allows.

The job's identity holds no role on the main vault except Key Vault Secrets User on the one secret `dbr-tavily-key`, behind `search_key_ready` (Dec 22 review): no job code reads any other secret there (`DBR_KEY_VAULT_URI` was never read and is no longer passed; the container-apps stack reads the vault only for its address, `DBR_APP_VAULT_URI`), and the vault holds the web UI's secrets, which a job with vault-wide Secrets User could read. Its old vault-wide grant, `job_reads_secrets`, is still in the state; removing its module block broke every plan ("Provider configuration not present", because each module carries its own provider block), so the block is back as an empty placeholder (`role_assignments` with `scopes = {}`) whose next apply deletes that role assignment, and the block goes in the change after that apply; if a job ever needs a main-vault secret, grant Secrets User on that named secret only, like the web UI's grants below. The web UI's identity (`id-kdcllc-dbr-web-prod`) holds it only on each of its own three secrets (`dbr-web-secret`, `dbr-web-allowed-principal-ids`, `dbr-web-auth-client-secret`), scoped `<vault id>/secrets/<name>`. A role assignment needs its scope to exist, so these grants are behind `web_secrets_ready` (default false; the workflow passes it from the GitHub variable `WEB_SECRETS_READY`, which the owner sets to true after adding the secrets, so no pull request is needed), and the web stack is applied only after this stack has granted them.

2026-12-22: `job_reads_search_key` grants the job's identity Key Vault Secrets User on the one main-vault secret `dbr-tavily-key` (scope `<vault id>/secrets/dbr-tavily-key`), behind `search_key_ready` (default false; the workflow passes it from the GitHub variable `SEARCH_KEY_READY`, which `scripts/setup-azure.sh` creates as false and the owner sets to true after adding the secret, then re-runs this stack). Terraform creates no secret, and the web UI's identity gets no new role.
