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
resource_group_layout: single
resource_group_name: rg-dbr-prod
working_directory: resources/web
tfvars:
  prod: envs/prod.tfvars
state_keys:
  prod: tfstate.dbr.web.prod
module_sources:
  - ../../modules/container_app
  - ../../modules/container_app_auth
  - ../../modules/container_app_custom_domain
providers:
  - hashicorp/azurerm >= 5.0.0, < 6.0.0
  - Azure/azapi >= 2.0.0, < 3.0.0 (sign-in, the ingress switch and the certificate binding only)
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
  the main vault as a whole and none of the job's (the job's identity holds none on the
  main vault either).
- **Mailbox settings.** The app gets `DBR_MAIL_VAULT_URI` (the mail vault's address,
  read with a `data` block; not a secret) and `AZURE_CLIENT_ID` (its identity's client
  ID), and the Mailbox page saves the mailbox settings there with
  `ManagedIdentityCredential`, after a connection check that logs in and leaves. No
  mail value passes through Terraform.
- **Run page: requests, not starts.** The app starts no job and holds no Azure
  management role on either job (no Container Apps Jobs Operator, Contributor or any
  other). Azure's job start operation takes an execution-template override, so any
  identity allowed to start a job could run any container under the job's identity,
  which reads the mail vault and the data share; the web UI's identity is kept out of
  that. The Run page's two buttons only write `run_requested_at` or
  `inbox_requested_at` into the household's settings file on the share, and the cycle
  job's `dbr scheduled`, every 15 minutes, honours them (see the container-apps stack
  and `docs/DEPLOY.md`). The app gets no job IDs and needs no apply when a job changes.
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
  then key-vaults (applied again); then web. The mail vault is created by the first
  key-vaults apply, so it exists before container-apps and web read it.
- **Custom domain.** The web UI is served at `https://dbr.moedim.dev`
  (`modules/container_app_custom_domain`, after the whole auth module, so after sign-in
  and external ingress). The zone `moedim.dev` (group `moedim-rg`) is only read with a
  `data` block; it serves the owner's other sites, and the stack never creates or
  changes it or any other record in it. The stack adds two records, TTL 300: TXT
  `asuid.dbr` (the environment's verification ID) and CNAME `dbr` to
  `<app>.<environment default domain>`. Then the custom domain (no certificate), a
  free Azure managed certificate (CNAME validation) and an azapi PATCH that sends only
  `customDomains` with `SniEnabled` and the certificate ID. On destroy a second action
  sends `Disabled` first, because Azure refuses to delete a certificate in use. Azure
  renews the certificate by itself while the CNAME stays. A wildcard record in the
  zone points elsewhere; the `dbr` record overrides it.
- **Sign-in at the custom domain.** The only redirect URI is
  `https://dbr.moedim.dev/.auth/login/aad/callback` (output `web_auth_redirect_uri`),
  so sign-in completes only there. The platform address still answers, with the
  sign-in redirect.
- **Binding is not self-healing.** The binding action is sent again only when its body
  changes, so a binding lost in Azure does not come back on a plain re-apply. It needs
  a one-off `-replace` of the action, which the deploy workflow does not offer.

2026-12-22: the web app gets `DBR_SEARCH_ENABLED` (shown read-only on the Sightings page; `"true"` since the owner raised search in PR #24) and no new role.

2026-12-22: every form post on `dbr.moedim.dev` got an empty 403 from built-in sign-in, before the container: the platform refuses a cookie-signed POST whose `Origin` is not an allowed external redirect URL (or a CORS origin), and it knows the app only by its default hostname. The auth config now lists the web UI's own address, `https://<web_subdomain>.<dns_zone_name>`, in `login.allowedExternalRedirectUrls` (module `container_app_auth`, variable `allowed_external_redirect_urls`, default empty, https origins only). The app's own CSRF token and origin checks still apply to every post.
