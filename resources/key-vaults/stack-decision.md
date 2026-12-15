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

RBAC-only vault with purge protection. Holds future secrets such as the removal mailbox credentials; the household file stays on the file share, not here. Whoever adds secrets needs the Key Vault Secrets Officer role on this vault, granted by hand.

The job's identity holds Key Vault Secrets User on the whole vault. The web UI's identity (`id-kdcllc-dbr-web-prod`) holds it only on each of its own three secrets (`dbr-web-secret`, `dbr-web-allowed-principal-ids`, `dbr-web-auth-client-secret`), scoped `<vault id>/secrets/<name>`. A role assignment needs its scope to exist, so these grants are behind `web_secrets_ready` (default false; the workflow passes it from the GitHub variable `WEB_SECRETS_READY`, which the owner sets to true after adding the secrets, so no pull request is needed), and the web stack is applied only after this stack has granted them.
