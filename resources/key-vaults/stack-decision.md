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
resource_group_layout: per-type
resource_group_name: rg-kdcllc-dbr-kv-prod
working_directory: resources/key-vaults
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.key-vaults.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/key_vault
  - ../../modules/role_assignment
  - ../../modules/role_assignments
upstream_domains:
  - identity
---
# Stack decision record: key-vaults

One environment, `prod`. There is no dev environment.

Two RBAC-only vaults with purge protection, both from `modules/key_vault`:

- `kv-kdcllc-dbr-prod`, the main vault: the web UI's three secrets and anything else the owner adds by hand (whoever adds secrets needs Key Vault Secrets Officer on it, granted by hand). The household file stays on the file share, not here.
- `kv-kdcllc-dbr-mail-prod` (`name_segment = "mail"`, 23 of Key Vault's 24 characters; the module checks the length), the mail vault: only the broker mailbox's settings, nine secrets named `dbr-smtp-{host,port,username,password}` and `dbr-imap-{host,port,username,password,authserv-id}`. The web UI's Mailbox page writes them after a connection check; the jobs read them at run time. Terraform creates the vault and its two roles and never a secret (no `azurerm_key_vault_secret` anywhere), so no mail value is ever in Terraform state.

On the mail vault, the web UI's identity holds **Key Vault Secrets Officer** (the smallest built-in role that can set a secret; it also reads them, which the connection check needs when the password is left blank) and the job's identity holds Key Vault Secrets User, both at the vault's scope. The web UI's identity has no role on the main vault as a whole. The pipeline may grant Secrets Officer because `scripts/setup-azure.sh` lists it among the roles its RBAC administrator condition allows.

The job's identity holds Key Vault Secrets User on the whole main vault. The web UI's identity (`id-kdcllc-dbr-web-prod`) holds it only on each of its own three secrets (`dbr-web-secret`, `dbr-web-allowed-principal-ids`, `dbr-web-auth-client-secret`), scoped `<vault id>/secrets/<name>`. A role assignment needs its scope to exist, so these grants are behind `web_secrets_ready` (default false; the workflow passes it from the GitHub variable `WEB_SECRETS_READY`, which the owner sets to true after adding the secrets, so no pull request is needed), and the web stack is applied only after this stack has granted them.
