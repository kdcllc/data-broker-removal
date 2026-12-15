# Deploying to Azure

The agent runs as one Azure Container Apps job, with the owner's web UI as a
scale-to-zero container app beside it. Terraform builds them from nine domain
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
| `openai` | `rg-kdcllc-dbr-oai-prod` | An Azure OpenAI account and the `match` model deployment; only the job's identity may call it (Cognitive Services OpenAI User) |
| `container-apps` | `rg-kdcllc-dbr-aca-prod` | `cae-kdcllc-dbr-prod` environment, the `caj-kdcllc-dbr-prod` job and, once the mail secrets exist, the inbox job (manual, no schedule; it gets only the IMAP secrets) |
| `monitoring` | `rg-kdcllc-dbr-mon-prod` | An email action group, an alert on failed job runs, and a monthly cost budget (default $25) for the app's resource groups |
| `web` | `rg-kdcllc-dbr-web-prod` | `ca-kdcllc-dbr-web-prod`, the web UI, in the job's environment (see [Web UI](#web-ui)) |

Key Vault, registry, storage and Azure OpenAI names are global. If one is taken, change
`organization_name` in every `envs/prod.tfvars` to the same new value, run both setup
scripts with `--org <new value>`, and use the new names in the commands below. If
`setup-azure.sh` has already run, keep its state storage and pipeline identity: run it
again with only `--acr-name acr<new value>dbrprod`, and use `--org` only for
`setup-web-auth.sh`.

Expected cost for one household: about $5 to $20 a month, mostly the Basic registry.
The job runs inside the Container Apps free grant. The model is billed per token and
is small for one household. The failed-job alert rule costs about $0.50 to $1.50 a
month; that is an estimate, not a quote. The budget mails you at 80% and 100% of the
amount, and does not stop anything.

## One-time setup

Run `scripts/setup-azure.sh` once, signed in with `az login` and `gh auth login`. It
needs `az`, `gh`, `jq` and `openssl`, and prints names, never secret values. On a new
subscription, register the Container Apps provider first:
`az provider register -n Microsoft.App`.

Do a dry run first. It prints every change and makes none:

```bash
ALERT_EMAIL=you@example.test ./scripts/setup-azure.sh --dry-run
```

Then run it for real. `ALERT_EMAIL` comes from the environment (or the script asks for
it). Without a terminal, add `--yes` to skip the confirmation; the script is safe to
run again.

```bash
ALERT_EMAIL=you@example.test ./scripts/setup-azure.sh
```

It creates:

- the Terraform state storage account and `tfstate` container (versioning and 14-day
  blob soft delete on);
- the pipeline identity, an app registration with a federated credential and no client
  secret;
- its roles: Storage Blob Data Contributor on the state container, Contributor on the
  subscription, and Role Based Access Control Administrator on the subscription,
  limited to granting AcrPull, AcrPush, Key Vault Secrets User and Cognitive Services
  OpenAI User;
- the GitHub environment `prod`, with you as required reviewer and deployments allowed
  from `main` only;
- the secrets and variables below.

| Where | Name | Value |
| --- | --- | --- |
| `prod` environment secret | `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | the pipeline identity and your subscription |
| `prod` environment secret | `ALERT_EMAIL` | the alert address (used only by Terraform Monitoring) |
| `prod` environment variable | `ACR_NAME` | `acrkdcllcdbrprod` |
| `prod` environment variable | `WEB_SECRETS_READY` | `false` (only when absent; `scripts/setup-web-auth.sh` sets it to `true`) |
| `prod` environment variable | `MAIL_SECRETS_READY` | `false` (only when absent; you set it to `true`, see [Mail settings](#mail-settings)) |
| repository variable | `TFSTATE_RESOURCE_GROUP`, `TFSTATE_STORAGE_ACCOUNT`, `TFSTATE_CONTAINER` | the state storage |
| repository variable | `AZURE_DEPLOY_ENABLED` | `true` (turns on the image push on a merge to main) |

Do not use the generic `create-azure-oidc.sh` script from the `terraform-azure` skill
for this repository. GitHub gives new repositories an immutable OIDC subject, so the
federated credential's subject is not the classic `repo:OWNER/NAME:...` form. The setup
script reads the repository's subject setting and writes the matching credential; a
credential with the wrong subject fails every sign-in.

## Deploy

Every workflow is started by hand from the **Actions** tab, from `main` only, and each
waits for your approval in the `prod` environment before it plans, applies or destroys.
Pull requests are not planned: CI validates them offline (format check, `init` without
a backend, `validate`). The Container Apps plan reads the
data share's storage account key, so a plan on a pull request would hand that key to
branch code.
Plans are never uploaded as artifacts either, because a plan file can hold secret
values; the plan is printed in the run's log only.

Run each workflow with `terraform_action: apply`, in this order. A stack's plan fails
until the stacks it reads from exist, which is expected.

1. Terraform Identity, then Terraform Observability
2. Terraform Key Vaults, Terraform Container Registry, Terraform Storage, Terraform OpenAI
3. **Image** (builds and pushes `dbr:latest`)
4. Terraform Container Apps
5. Terraform Monitoring (if its first apply is after December 2026, first set
   `budget_start_date` in `resources/monitoring/envs/prod.tfvars` to the first day of the
   current month and merge that)
6. `scripts/setup-web-auth.sh` (yours: see [Web UI](#web-ui))
7. Terraform Key Vaults again (the web secrets are now ready)
8. Terraform Web

Two things about the queue. GitHub keeps one queued run per stack: a third run of the
same stack cancels the second, so wait for a run before starting another of that
stack. And a merge that touches the app starts an Image run on its own; do not approve
it before Terraform Container Registry has been applied, because there is no registry
to push to yet.

### After the first deploy: new code

Terraform creates the web app and the jobs with `dbr:latest` and then leaves their
image alone. Each **Image** run pushes `dbr:<commit>` and `dbr:latest`, then moves the
web app and both jobs to `dbr:<commit>`, so the running app always shows which commit
it is on. An app or job that does not exist yet is skipped.

Code reaches Azure only through an **Image** run:

- With the repository variable `AZURE_DEPLOY_ENABLED` set to `true`, a merge to `main`
  that touches the app starts **Image** on its own. It still waits for your approval in
  the `prod` environment.
- Without it, merges deploy nothing. Start **Image** by hand from the Actions tab.

Terraform workflows are only for infrastructure changes (`resources/`, `modules/`). They
never run on a merge.

Image runs go one at a time, in the order they started, and a waiting run is never
cancelled. If two runs wait for approval and you approve the older one last, it still
won't move an app back: a run started by a merge leaves alone any app or job that
already runs a newer commit, and says so in its log.

The `image_tag` Terraform variable now only sets the image an app or job is created
with. Changing it does nothing to an app or job that already exists.

To roll back to an earlier commit, open that commit's **Image** run in the Actions tab
and choose **Re-run all jobs**. A re-run, like a run you start by hand, always moves
the apps, even to an older commit. Approve it in `prod` as usual. Each run's log lists
a "Moved ..." line for each app or job it moved.

## Your household file

Write `household.yaml` from `examples/household.example.yaml` on your own computer,
one profile per family member with their consent. Upload it straight to the share;
it never goes into git or a workflow. You need the **Storage File Data Privileged
Contributor** role on the storage account for this; give it to yourself once:

```bash
az role assignment create --role "Storage File Data Privileged Contributor" \
  --assignee-object-id "$(az ad signed-in-user show --query id -o tsv)" \
  --assignee-principal-type User --output none \
  --scope "$(az storage account show --name stkdcllcdbrprod --query id -o tsv)"
```

```bash
az storage file upload --auth-mode login --enable-file-backup-request-intent \
  --account-name stkdcllcdbrprod --share-name dbr-data \
  --source ./household.yaml --path household.yaml
```

## Mail settings

The alias mailbox's settings (`DBR_SMTP_*` and `DBR_IMAP_*`, listed in `.env.example`)
become Container Apps secrets that reference Key Vault secrets, read by the job's
managed identity, so no mail password is in Terraform state, a workflow or the image.
Until you turn them on, the job neither sends nor reads mail and the inbox job does
not exist.

To turn mail on:

1. Add seven secrets to `kv-kdcllc-dbr-prod` (you need Key Vault Secrets Officer on the
   vault): `dbr-smtp-host`, `dbr-smtp-username`, `dbr-smtp-password`, `dbr-imap-host`,
   `dbr-imap-username`, `dbr-imap-password` and `dbr-imap-authserv-id`. Read each value
   without echo and store it without a trailing newline, so it stays out of your shell
   history and the server gets it exact:

   ```bash
   read -rs VALUE
   FILE="$(mktemp)"   # readable only by you
   printf '%s' "$VALUE" >"$FILE"
   az keyvault secret set --vault-name kv-kdcllc-dbr-prod \
     --name dbr-smtp-password --file "$FILE" --output none
   rm -f "$FILE"; unset VALUE FILE
   ```

2. Set the `prod` environment variable `MAIL_SECRETS_READY` to `true`.
3. Run **Terraform Container Apps**. The main job gets only the three
   SMTP ones; the new inbox job gets only the four IMAP ones (it reads untrusted mail,
   so it is never given the SMTP password). The mail ports are the defaults, 587 and 993.
4. Start the inbox job by hand when you want the replies read:

   ```bash
   az containerapp job start --name caj-kdcllc-dbr-inbox-prod \
     --resource-group rg-kdcllc-dbr-aca-prod --query name -o tsv
   ```

### Using a Gmail mailbox

The broker mailbox can be a new Gmail account kept only for this. The code needs no
change for Gmail: it sends with STARTTLS on port 587 and reads over TLS on port 993,
which are the defaults. These steps are yours to do:

1. Create a new Gmail account for broker mail only. Don't use your own mailbox.
2. Turn on 2-Step Verification for it (Google Account, Security).
3. Make an app password (Google Account, Security, App passwords). Google shows it
   once, as four groups of letters; enter it without the spaces.
4. IMAP is on for new Gmail accounts. If Gmail's settings still show an IMAP switch
   (Settings, Forwarding and POP/IMAP), turn it on.
5. Add the seven secrets as in step 1 above, with these values:

   | Secret | Value |
   | --- | --- |
   | `dbr-smtp-host` | `smtp.gmail.com` |
   | `dbr-smtp-username` | the new Gmail address |
   | `dbr-smtp-password` | the app password |
   | `dbr-imap-host` | `imap.gmail.com` |
   | `dbr-imap-username` | the new Gmail address |
   | `dbr-imap-password` | the app password |
   | `dbr-imap-authserv-id` | `mx.google.com` |

6. Set `contact_email` in your household file to the same Gmail address. Gmail
   replaces a From address that isn't the signed-in account, so requests must go out
   from that address.
7. Check the authserv-id: send the new address a mail from another account, open it
   in Gmail, choose **Show original**, and confirm the top `Authentication-Results:`
   line starts with `mx.google.com`. Then do the forged-header test described below.
8. Carry on from step 2 above (`MAIL_SECRETS_READY`, then **Terraform Container Apps**).

Two things to know about Gmail. The inbox job reads only the Inbox folder, so a
broker reply that Gmail puts in Spam isn't read; look in Spam now and then and mark
broker mail as not spam. And a new account that sends many similar mails at once can
be held by Google, so the first sends should go out a few at a time.

`dbr-imap-authserv-id` is not really a secret, but it is kept in Key Vault with the
rest so one place holds the mailbox settings. It is the authserv-id the mailbox
provider's receiving server puts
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

The job gets `AZURE_OPENAI_ENDPOINT` and the deployment name from the `openai` stack.
Broker replies the rules cannot place (subject and up to 4,000 characters of text) are
sent to the owner's Azure OpenAI deployment for classification.

## Run the check

```bash
az containerapp job start --name caj-kdcllc-dbr-prod \
  --resource-group rg-kdcllc-dbr-aca-prod --query name -o tsv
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
Container Registry stacks read the web identity `id-kdcllc-dbr-web-prod` to grant
it its roles, so their plans fail until the identity stack has created it. The vault,
the container apps environment and the registry must exist too.

Run `scripts/setup-web-auth.sh` (dry run first with `--dry-run`; `--yes` without a
terminal). It needs `az`, `gh`, `jq` and `openssl`, and you need Key Vault Secrets
Officer on the vault (the script gives it to you if you lack it). It:

1. creates the app registration `dbr-web` for this directory only, with the redirect
   URI built from the environment's domain and ID tokens on;
2. requires assignment on its enterprise application and assigns only you, so Entra
   itself turns everyone else away before the app is reached;
3. stores three secrets in `kv-kdcllc-dbr-prod` without echoing them or leaving a
   newline: `dbr-web-secret` (signs the CSRF cookie), `dbr-web-allowed-principal-ids`
   (your own object ID) and `dbr-web-auth-client-secret` (a one-year client secret).
   It keeps ones that exist, so running it again does not rotate them;
4. sets the `prod` environment variables `WEB_AUTH_CLIENT_ID` and `WEB_SECRETS_READY`
   (`true`). Only the Terraform Web workflow reads the client ID
   (`environment_tf_vars: web_auth_client_id=WEB_AUTH_CLIENT_ID`, which the shared
   `tf-deploy-base.yaml` passes to plan as `TF_VAR_web_auth_client_id`) and
   Terraform Key Vaults reads `WEB_SECRETS_READY`; neither is committed. The tenant
   comes from the pipeline's own sign-in.

The app reads the secrets as Container Apps secrets that reference these Key Vault
secrets with its own identity, so no value is in Terraform state, a workflow, the
image or the repo.

Then, in order: run **Terraform Key Vaults** (a role assignment needs its scope to
exist, so the per-secret grants for the web identity wait until the secrets exist and
`WEB_SECRETS_READY` is `true`), run **Image** first if the image predates the web UI,
and run **Terraform Web**. Without the three secrets and the grants, the app cannot read
its secrets and its creation fails. Terraform Web prints `web_url`. Open it and accept
Microsoft's one-time consent prompt as the directory's administrator.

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
- **Client secret expiry.** Before it expires, run
  `scripts/setup-web-auth.sh --rotate-client-secret`: it adds a new client secret to the
  registration and stores it as a new version of `dbr-web-auth-client-secret`. Then
  restart the revision (or let it scale to zero and back).
- **Turning sending on** is not done here. It stays the owner's decision and a change
  of `DBR_SENDING_ENABLED` for the job (and the web app, so the page shows the truth).

To try the UI on your own computer instead: `uv sync --extra web`, then
`uv run dbr web --local` (no sign-in, bound to 127.0.0.1 only, and it answers only
requests addressed to 127.0.0.1, localhost or [::1], so a web page elsewhere cannot
reach it through a look-alike host name).

## Alerts and budget

The `monitoring` stack watches the Log Analytics workspace for job runs that fail
(`BackoffLimitExceeded` or `DeadlineExceeded`), checking every 15 minutes over a
30-minute window. It mails the `ALERT_EMAIL` address once when a failure starts, not
on every check, and again when it resolves. The budget mails the same address at 80%
and 100% of the monthly amount.

To test the alert after Terraform Monitoring is applied, start the job once with a
command `dbr` does not have. It exits 2 before it reads anything:

```bash
az containerapp job start --name caj-kdcllc-dbr-prod --resource-group rg-kdcllc-dbr-aca-prod \
  --image acrkdcllcdbrprod.azurecr.io/dbr:latest --container-name main \
  --cpu 0.5 --memory 1Gi --args no-such-command --query name -o tsv
```

This changes that one run only. The job retries once and then fails. Allow up to about
30 minutes for the mail: the check runs every 15 minutes and logs arrive late. The
resolve mail comes later, after the failure has left the 30-minute window.

## Model upgrades

Azure retires model versions on its own schedule. When Azure moves the deployed model
to a new version, set `model_version` in `resources/openai` to match, then apply
Terraform OpenAI, so Terraform does not try to move it back.

## Tearing down

Run the same workflows with `terraform_action: destroy` and the `confirm_destroy`
box ticked, in reverse order: Terraform Web, Terraform Monitoring, Terraform
Container Apps, Terraform OpenAI, Terraform Storage, Terraform Container Registry,
Terraform Key Vaults, Terraform Observability, Terraform Identity. Key Vault purge protection keeps the vault name
reserved for the soft-delete period.
