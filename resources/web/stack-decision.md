---
domain: web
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
resource_group_name: rg-kdcllc-dbr-web-prod
working_directory: resources/web
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.web.prod
module_sources:
  - ../../modules/resource_group
  - ../../modules/container_app
  - ../../modules/container_app_auth
  - ../../modules/role_assignments
providers:
  - hashicorp/azurerm >= 5.0.0, < 6.0.0
  - Azure/azapi >= 2.0.0, < 3.0.0 (sign-in and the ingress switch only)
upstream_domains:
  - identity
  - key-vaults
  - container-registry
  - container-apps
---
# Stack decision record: web

One environment, `prod`. There is no dev environment.

The owner's web UI, `ca-kdcllc-dbr-web-prod`, in its own stack and state so the job's
`container-apps` stack stays unchanged. It joins the job's Container Apps environment
(`cae-kdcllc-dbr-prod`) and mounts the same `dbr-data` share, both read with `data`
blocks, and runs the same image as `dbr web --host 0.0.0.0` with `DBR_WEB_AUTH=entra`
and `DBR_SENDING_ENABLED=false`: HTTPS ingress only (plain HTTP is redirected), target
port 8000, 0.25 vCPU and 0.5Gi, min 0 and max 1 replicas, so it scales to zero.

- **Never public without sign-in.** `modules/container_app` always creates the app with
  internal ingress and ignores later changes to `external_enabled`.
  `modules/container_app_auth` then creates the authConfig (azapi
  `Microsoft.App/containerApps/authConfigs@2024-03-01`) and only after it, through
  `depends_on`, an `azapi_resource_action` (`method = "PATCH"`, `when = "apply"`)
  sets `properties.configuration.ingress.external = true`, sending only that property
  rather than reading and rewriting the whole app. On destroy the reverse holds: an
  `azapi_resource_action` with `when = "destroy"` patches ingress back to internal
  before the authConfig is deleted. azurerm 5.x has no resource for Container Apps
  built-in authentication, hence azapi, bounded to 2.x.
- **Sign-in settings.** Platform on, Entra ID provider,
  `unauthenticatedClientAction = RedirectToLoginPage` (the API's form of "require
  authentication"), HTTPS required; anonymous access and excluded paths are never set.
- **Its own identity.** `id-kdcllc-dbr-web-prod` (identity stack) holds only AcrPull on
  the registry (container-registry stack), Key Vault Secrets User on each of its
  three secrets, scoped `<vault id>/secrets/<name>`, and Key Vault Secrets Officer on
  the mail vault `kv-kdcllc-dbr-mail-prod` only (key-vaults stack). It holds no role on
  the main vault as a whole and none of the job's.
- **Mailbox settings.** The app gets `DBR_MAIL_VAULT_URI` (the mail vault's address,
  read with a `data` block; not a secret) and `AZURE_CLIENT_ID` (its identity's client
  ID), and the Mailbox page saves the mailbox settings there with
  `ManagedIdentityCredential`, after a connection check that logs in and leaves. No
  mail value passes through Terraform.
- **Run page: starting the two jobs.** The app gets `DBR_CYCLE_JOB_ID` and
  `DBR_INBOX_JOB_ID`, the resource IDs of `caj-kdcllc-dbr-prod` and
  `caj-kdcllc-dbr-inbox-prod`, looked up by name and type with `data "azurerm_resources"`
  (azurerm 5.x has no data source for a Container Apps job); a postcondition fails the
  plan unless each lookup finds exactly one job, so container-apps must be applied
  first. The IDs hold the subscription ID; they are read at apply time and end up only
  in Azure (state and the app's environment), never in the repo. `module
  "web_starts_jobs"` grants the app's identity **Container Apps Jobs Operator** at each
  job's scope only (`modules/role_assignments`, keys `cycle` and `inbox`). The page
  calls Azure Resource Manager's Jobs_Start (`api-version=2024-03-01`) with no body,
  so a job always runs as configured; the role is for running jobs (read, start and
  stop a run), not for changing a job's command, image or identity. The offline
  least-privilege snapshot (`azure-rbac-least-privilege`, 2026-04-20) lists no
  `Microsoft.App/jobs` operations and offers only Contributor and Owner for
  `Microsoft.App/jobs/start/action`; Contributor at the job would let the page rewrite
  the job's command and run any code as the job's identity, so it is not used. The
  role's name is taken from Azure's built-in role list, not that snapshot: check its
  permissions before the first apply (see `docs/DEPLOY.md`). The pipeline's RBAC
  administrator condition (`scripts/setup-azure.sh`) lists the role, or the grant
  fails. When container-apps replaces a job (a trigger change does), Azure removes the
  role assignment with it: apply web again afterwards.
- **Secrets.** `DBR_WEB_SECRET`, `DBR_WEB_ALLOWED_PRINCIPAL_IDS` and the sign-in client
  secret are Container Apps secrets that reference version-less Key Vault secrets
  (`dbr-web-secret`, `dbr-web-allowed-principal-ids`, `dbr-web-auth-client-secret`).
  No value is in Terraform state, tfvars or the repo. **The three secrets must exist,
  and the key-vaults stack must have granted them (GitHub variable `WEB_SECRETS_READY` = true), before
  this stack is applied**; otherwise the app cannot read them and its creation fails.
- **IDs.** The tenant comes from `data.azurerm_client_config` (the pipeline's own
  sign-in). The app registration's client ID is `var.web_auth_client_id`, with no
  default, passed only by `terraform-web.yaml` (`environment_tf_vars:
  web_auth_client_id=WEB_AUTH_CLIENT_ID`) from the `prod` GitHub environment. Owner
  object IDs live only in the Key Vault secret.
- **Apply order.** identity, observability; key-vaults, container-registry, storage;
  image; openai; container-apps; the owner's secrets and GitHub variable `WEB_SECRETS_READY` = true,
  then key-vaults (applied again); then web, always after container-apps (it looks
  the jobs up and grants a role on each). The mail vault is created by the first
  key-vaults apply, so it exists before container-apps and web read it.
