---
domain: identity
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
working_directory: resources/identity
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.identity.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/user_assigned_identity
upstream_domains: []
---
# Stack decision record: identity

One environment, `prod`. There is no dev environment.

This stack owns the app's only resource group, `rg-dbr-prod`; every other stack reads it by name.

Two user-assigned identities: the job's (`id-kdcllc-dbr-prod`) and the web UI's (`id-kdcllc-dbr-web-prod`). Their roles are granted by the stacks that own each target (registry pull, Key Vault secrets), so this stack needs no upstream reads. The web UI's identity gets only AcrPull on the registry, Key Vault Secrets User on each of its own three secrets and Key Vault Secrets Officer on the mail vault (to save the mailbox settings), never a role on the main vault as a whole. The job's identity holds no role on the main vault except Key Vault Secrets User on the one secret `dbr-tavily-key`, behind `search_key_ready` (its old vault-wide Secrets User grant was removed on Dec 22).

2026-12-22: no change to the identities; the key-vaults stack now grants the job's identity Key Vault Secrets User on the single main-vault secret `dbr-tavily-key` (behind `search_key_ready`). The web UI's identity gets no new role.
