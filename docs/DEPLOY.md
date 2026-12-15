# Deploying to Azure

The agent runs as one Azure Container Apps job, with the owner's web UI as a
scale-to-zero container app beside it. Terraform builds them from seven domain
stacks under `resources/`, each with its own state file and workflow. Sending stays
off: the job's `DBR_SENDING_ENABLED` is fixed to `false`, and it runs `dbr check`
(reads your household file and the catalog, contacts no broker) until the browser
worker can search broker sites.

Everything below runs in **your** Azure subscription and GitHub repository settings.
No subscription, tenant or client ID is ever committed; they live in GitHub secrets.

## What gets created

| Stack | Resource group | Resources |
| --- | --- | --- |
| `identity` | `rg-kdcllc-dbr-id-prod` | `id-kdcllc-dbr-prod`, the job's managed identity, and `id-kdcllc-dbr-web-prod`, the web UI's |
| `observability` | `rg-kdcllc-dbr-obs-prod` | `log-kdcllc-dbr-prod`, Log Analytics with a 0.5 GB daily cap |
| `key-vaults` | `rg-kdcllc-dbr-kv-prod` | `kv-kdcllc-dbr-prod`, RBAC-only, purge protection; job can read secrets; the web UI can read only its own three, once they exist |
| `container-registry` | `rg-kdcllc-dbr-acr-prod` | `acrkdcllcdbrprod`, Basic, admin off; job and web UI pull, pipeline pushes |
| `storage` | `rg-kdcllc-dbr-st-prod` | `stkdcllcdbrprod` with the `dbr-data` file share (your `/data`) |
| `container-apps` | `rg-kdcllc-dbr-aca-prod` | `cae-kdcllc-dbr-prod` environment and the `caj-kdcllc-dbr-prod` job |
| `web` | `rg-kdcllc-dbr-web-prod` | `ca-kdcllc-dbr-web-prod`, the web UI, in the job's environment (see [Web UI](#web-ui)) |

Key Vault, registry and storage names are global. If one is taken, change
`organization_name` in every `envs/prod.tfvars` to the same new value.

Expected cost for one household: about $5 to $10 a month, mostly the Basic registry.
The job runs inside the Container Apps free grant.

## One-time setup

The bootstrap and OIDC scripts come from the `terraform-azure` skill in the
kdcllc-azure skill pack (`scripts/bootstrap-tfstate.sh` and
`scripts/create-azure-oidc.sh`). Run them signed in with `az login` to the
subscription you want to use.

1. **Remote state.** Create the state storage once:

   ```bash
   ./scripts/bootstrap-tfstate.sh \
     --resource-group-name rg-kdcllc-tfstate-prod \
     --location eastus \
     --storage-account-name stkdcllctfstateprod \
     --container-name tfstate \
     --resource dbr \
     --environment prod
   ```

2. **GitHub environment.** In the repository settings, create an environment named
   `prod` and add yourself as a required reviewer, so no apply or destroy runs
   without your approval.

3. **Pipeline identity.** Create the OIDC app registration scoped to that environment:

   ```bash
   ./scripts/create-azure-oidc.sh --host github \
     --github-org kdcllc --github-repo data-broker-removal --github-environment prod \
     --state-resource-group rg-kdcllc-tfstate-prod \
     --state-storage-account stkdcllctfstateprod \
     --assign-state-role
   ```

   Then give that identity **Contributor** on the subscription, so it can create the
   resource groups, and **Role Based Access Control Administrator** limited to
   AcrPull, AcrPush and Key Vault Secrets User, so it can grant only those roles.

4. **Secrets and variables.**

   | Where | Name | Value |
   | --- | --- | --- |
   | `prod` environment secret | `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | printed by the OIDC script |
   | `prod` environment variable | `ACR_NAME` | `acrkdcllcdbrprod` |
   | repository variable | `TFSTATE_RESOURCE_GROUP` | `rg-kdcllc-tfstate-prod` |
   | repository variable | `TFSTATE_STORAGE_ACCOUNT` | `stkdcllctfstateprod` |
   | repository variable | `TFSTATE_CONTAINER` | `tfstate` |
   | repository variable | `AZURE_DEPLOY_ENABLED` | `true` (turns on plans for pull requests and the image push) |
   | `prod` environment variable | `WEB_AUTH_CLIENT_ID` | the web UI's app registration client ID, used only by Terraform Web (see [Web UI](#web-ui)) |

## Deploy

Run each workflow from the **Actions** tab with `terraform_action: apply`, in this
order. A stack's plan fails until the stacks it reads from exist, which is expected.

1. Terraform Identity, Terraform Observability
2. Terraform Key Vaults, Terraform Container Registry, Terraform Storage
3. **Image** (builds and pushes `dbr:latest`)
4. Terraform Container Apps
5. The web UI, when you want it: the one-time setup in [Web UI](#web-ui) (yours),
   then Terraform Key Vaults again, then Terraform Web. In short:
   identity → observability → key-vaults, container-registry, storage → image →
   container-apps → your app registration and three secrets → key-vaults
   (`web_secrets_ready = true`) → web.

## Your household file

Write `household.yaml` from `examples/household.example.yaml` on your own computer,
one profile per family member with their consent. Upload it straight to the share;
it never goes into git or a workflow. You need the **Storage File Data Privileged
Contributor** role on the storage account for this.

```bash
az storage file upload --auth-mode login --enable-file-backup-request-intent \
  --account-name stkdcllcdbrprod --share-name dbr-data \
  --source ./household.yaml --path household.yaml
```

## Mail settings

The alias mailbox's settings (`DBR_SMTP_*` and `DBR_IMAP_*`, listed in `.env.example`)
become Container Apps secrets that reference Key Vault secrets, read by the job's
managed identity, so no mail password is in Terraform state, a workflow or the image.
They are added later, together with the job's schedule; until then the job neither
sends nor reads mail.

`DBR_IMAP_AUTHSERV_ID` goes in with them. It is not a secret (a plain environment
variable is fine): it is the authserv-id the mailbox provider's receiving server puts
first in its `Authentication-Results` header (look at the raw source of any received
mail). The inbox trusts SPF, DKIM and DMARC verdicts only from that server, and only
from the topmost `Authentication-Results` header of a mail. **Without `DBR_IMAP_AUTHSERV_ID` no mail is authenticated:** every broker reply
is recorded as unverified, a "removed" reply never counts as confirmed and no
confirmation link is opened.

Before setting it, check that the provider meets RFC 8601 section 5: it must add its
own `Authentication-Results` header to every incoming mail, at the top, and must remove
any incoming `Authentication-Results` header that already carries its authserv-id. A
provider that does not strip them lets a sender forge a pass. Send a
test mail with a hand-written `Authentication-Results: <your authserv-id>; dmarc=pass`
header from an outside account and look at the raw source: that header must be gone.

With `AZURE_OPENAI_ENDPOINT` set, broker replies the rules cannot place (subject and up
to 4,000 characters of text) are sent to the owner's Azure OpenAI deployment for
classification.

## Run the check

```bash
az containerapp job start --name caj-kdcllc-dbr-prod --resource-group rg-kdcllc-dbr-aca-prod
```

The job's log shows ids and counts only, for example
`household my-family: 4 members, 3 may act` and `sending: off`.

## Web UI

`ca-kdcllc-dbr-web-prod` serves `dbr web` from the same image, next to the job: the
overview, family, brokers, inbox and history pages (see the README). It never sends,
searches, opens links or changes the send gate (`DBR_SENDING_ENABLED` is `false` here
too, and the page only shows it). It scales to zero: when nobody has looked for a while
no replica runs and nothing is billed, and the first page after that takes a few
seconds to start.

**Who gets in.** Two locks, both needed:

1. **Built-in authentication (Entra ID)** in front of the app, set by Terraform
   (`modules/container_app_auth`): anyone not signed in is sent to the Microsoft
   sign-in page, and HTTPS is required. The platform then adds
   `X-MS-CLIENT-PRINCIPAL-ID` (the signed-in object ID) to each request and strips any
   `X-MS-*` header a client sends, which is why the app can trust it. **The app must
   only be reached through built-in authentication:** never set anonymous access or
   excluded paths in its auth settings, never turn authentication off, and add no other
   way in (another port, a TCP ingress or a proxy that calls the container directly).
2. **The app's allow-list**, `DBR_WEB_ALLOWED_PRINCIPAL_IDS`: comma-separated Entra
   object IDs. A request without the header, from anyone not on the list, or with an
   empty list gets a plain 403 page: an empty list lets no one in, and an entry that is
   not a GUID (such as `none`) matches no one.

Every form also carries a CSRF token, and a form post whose `Origin` is another site
or whose `Sec-Fetch-Site` is `cross-site` is refused.

### Never public without sign-in

The web stack (`resources/web`, workflow **Terraform Web**) creates the app with
**internal** ingress first, then puts built-in authentication in front of it, and only
then switches ingress to external (an `azapi_resource_action` PATCH, run on apply,
that depends on the authConfig and sends only that one setting). Terraform ignores
later changes to that one setting on the app itself, so it never flips it back. On
destroy the order reverses: ingress is patched back to
internal before the authConfig is removed. At no point is the app reachable from the
internet without sign-in.

The app has its own identity, `id-kdcllc-dbr-web-prod`, with only AcrPull on the
registry and Key Vault Secrets User on each of its three secrets (scoped to the
secret, not the vault). It shares nothing with the job's identity.

### One-time setup (yours: it is account security)

**On an existing deployment, apply Terraform Identity first.** The Key Vaults and
Container Registry stacks now read the web identity `id-kdcllc-dbr-web-prod` to grant
it its roles, so their plans fail until the identity stack has created it.

1. **App registration.** In the Microsoft Entra admin center, under App registrations,
   create a new registration named `dbr-web`, for accounts in this directory only.
   Leave the redirect URI empty for now. Under Authentication, add the Web platform
   and tick **ID tokens**. Under Certificates & secrets, create a client secret and
   note when it expires. Under Enterprise applications, open `dbr-web`, set
   **Assignment required** to Yes, and assign only yourself under Users and groups, so
   Entra itself turns everyone else away before the app is reached.
2. **GitHub variable.** Copy the registration's Application (client) ID into the `prod`
   environment variable `WEB_AUTH_CLIENT_ID`. Only the Terraform Web workflow reads it
   (`environment_tf_vars: web_auth_client_id=WEB_AUTH_CLIENT_ID`, which the shared
   `tf-deploy-base.yaml` passes to plan as `TF_VAR_web_auth_client_id`); it is never
   committed, and without it the web plan stops with a message naming it. The tenant
   comes from the pipeline's own sign-in.
3. **Key Vault secrets, before anything else of the web stack.** Add three secrets to
   `kv-kdcllc-dbr-prod` (you need Key Vault Secrets Officer on the vault). Values are
   read without echoing, so they stay out of your shell history:

   ```bash
   # signs the CSRF cookie: 48 random bytes
   az keyvault secret set --vault-name kv-kdcllc-dbr-prod --name dbr-web-secret \
     --value "$(openssl rand -base64 48)" --output none
   # who may use the UI: your own object ID (comma-separate more if needed)
   az keyvault secret set --vault-name kv-kdcllc-dbr-prod --name dbr-web-allowed-principal-ids \
     --value "$(az ad signed-in-user show --query id -o tsv)" --output none
   # the app registration's client secret from step 1
   read -rs CLIENT_SECRET
   az keyvault secret set --vault-name kv-kdcllc-dbr-prod --name dbr-web-auth-client-secret \
     --value "$CLIENT_SECRET" --output none
   unset CLIENT_SECRET
   ```

   The app reads them as Container Apps secrets that reference these Key Vault
   secrets with its own identity, so no value is in Terraform state, a workflow, the
   image or the repo.
4. **Grant the web identity its secrets.** A role assignment needs its scope to exist,
   so the per-secret grants wait for step 3. Set `web_secrets_ready = true` in
   `resources/key-vaults/envs/prod.tfvars` (a pull request), then apply **Terraform Key
   Vaults**.
5. **Apply Terraform Web** (and run **Image** first if the image predates the web UI).
   Its outputs print `web_url` and `web_auth_redirect_uri`. The three secrets and the
   grants of step 4 must exist first; without them the app cannot read its secrets and
   its creation fails.
6. **Redirect URI.** Add `web_auth_redirect_uri`
   (`https://<the app's host>/.auth/login/aad/callback`) to the registration's Web
   platform. Then open `web_url` and sign in.

The container runs `dbr web --host 0.0.0.0` (`dbr web` binds 127.0.0.1 unless told
otherwise). In entra mode `dbr web` refuses to start unless `CONTAINER_APP_NAME` is set,
which Azure Container Apps sets, so it never runs on a host without the platform's
sign-in in front of it.

### Changing it later

- **Allow-list.** Set a new version of `dbr-web-allowed-principal-ids`. Key Vault
  references are version-less, so the new value takes effect when the app restarts
  (restart its revision) or next scales up from zero, not on a schedule. Only entries
  shaped like an Entra object ID (a GUID) count; anything else matches no one. To lock
  everyone out at once, set it to a placeholder that matches no one, such as `none`,
  and restart the revision.
- **Client secret expiry.** Before it expires, create a new client secret in the
  registration, store it as a new version of `dbr-web-auth-client-secret`, and restart
  the revision (or let it scale to zero and back).
- **Turning sending on** is not done here. It stays the owner's decision and a change
  of `DBR_SENDING_ENABLED` for the job (and the web app, so the page shows the truth).

To try the UI on your own computer instead: `uv sync --extra web`, then
`uv run dbr web --local` (no sign-in, bound to 127.0.0.1 only, and it answers only
requests addressed to 127.0.0.1, localhost or [::1], so a web page elsewhere cannot
reach it through a look-alike host name).

## Tearing down

Run the same workflows with `terraform_action: destroy` and the `confirm_destroy`
box ticked, in reverse order, Terraform Web first. Key Vault purge protection keeps the vault name
reserved for the soft-delete period.
