# Deploying to Azure

The agent runs as one Azure Container Apps job, with the owner's web UI as a
scale-to-zero container app beside it. Terraform builds them from nine domain
stacks under `resources/`, each with its own state file and workflow. Sending stays
off: the job's `DBR_SENDING_ENABLED` (the Azure switch of the two-key
[send gate](#the-send-gate)) is fixed to `false`. The job runs `dbr scheduled`
every 15 minutes: it honours the requests you make on the web UI's **Run** page and
follows the schedule you pick there, which is off until you choose weekly or monthly
(see [Schedule and run now](#schedule-and-run-now)).
While the bundled search flows are empty, a scheduled cycle visits no broker site.

Everything below runs in **your** Azure subscription and GitHub repository settings.
No subscription, tenant or client ID is ever committed; they live in GitHub secrets.

## What gets created

| Stack | Resource group | Resources |
| --- | --- | --- |
| `identity` | `rg-kdcllc-dbr-id-prod` | `id-kdcllc-dbr-prod`, the job's managed identity, and `id-kdcllc-dbr-web-prod`, the web UI's |
| `observability` | `rg-kdcllc-dbr-obs-prod` | `log-kdcllc-dbr-prod`, Log Analytics with a 0.5 GB daily cap |
| `key-vaults` | `rg-kdcllc-dbr-kv-prod` | `kv-kdcllc-dbr-prod`, RBAC-only, purge protection; job can read secrets; the web UI can read only its own three, once they exist. `kv-kdcllc-dbr-mail-prod`, the mail vault, the same way: only the mailbox settings; the web UI may write them, the jobs read them |
| `container-registry` | `rg-kdcllc-dbr-acr-prod` | `acrkdcllcdbrprod`, Basic, admin off; job and web UI pull, pipeline pushes |
| `storage` | `rg-kdcllc-dbr-st-prod` | `stkdcllcdbrprod` with the `dbr-data` file share (your `/data`) |
| `openai` | `rg-kdcllc-dbr-oai-prod` | An Azure OpenAI account and the `match` model deployment; only the job's identity may call it (Cognitive Services OpenAI User) |
| `container-apps` | `rg-kdcllc-dbr-aca-prod` | `cae-kdcllc-dbr-prod` environment, the `caj-kdcllc-dbr-prod` job (`dbr scheduled`, every 15 minutes) and the `caj-kdcllc-dbr-inbox-prod` inbox job (manual; it reads only the IMAP settings) |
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
  limited to granting AcrPull, AcrPush, Key Vault Secrets User, Key Vault Secrets
  Officer (for the web UI on the mail vault) and Cognitive Services OpenAI User;
- the GitHub environment `prod`, with you as required reviewer and deployments allowed
  from `main` only;
- the secrets and variables below.

| Where | Name | Value |
| --- | --- | --- |
| `prod` environment secret | `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | the pipeline identity and your subscription |
| `prod` environment secret | `ALERT_EMAIL` | the alert address (used only by Terraform Monitoring) |
| `prod` environment variable | `ACR_NAME` | `acrkdcllcdbrprod` |
| `prod` environment variable | `WEB_SECRETS_READY` | `false` (only when absent; `scripts/setup-web-auth.sh` sets it to `true`) |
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
9. Save the broker mailbox on the web UI's **Settings, Mailbox** page (see
   [Mail settings](#mail-settings))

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

**Before rolling back to an image older than the two-key send gate** (the commit that
added the household's switch on the Sending page), make sure the Azure switch
(`DBR_SENDING_ENABLED`) is `"false"`, with the reviewed Terraform apply described in
[The send gate](#the-send-gate) if you had turned it on. An older image ignores the
household's switch and its letter check, so with the Azure switch on it would send on
that switch alone. While the Azure switch stays `"false"`, as it does in this
repository, a rollback sends nothing.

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

The broker mailbox is set up in the web UI: **Settings, Mailbox**. Choose Gmail or
Other, enter the mailbox address and its app password, and press **Check and save**.
The page first checks the settings: it logs in to the SMTP server (STARTTLS on 587, or
TLS on 465, with certificate checks) and quits, and logs in to the IMAP server, opens
the Inbox read-only and logs out. Nothing is sent and no mail is read. Only if both
logins work does it save, and then only to the mail Key Vault
`kv-kdcllc-dbr-mail-prod`, never to disk. A failed check shows which side failed and
the error's type, never the server's text. Only one check runs at a time; while one
(or a thread of one that timed out) is still running, the page says so and checks
nothing. The page shows, for each side, whether it is set and when it was last saved,
and fills in the form (provider, address, servers, ports, authserv-id) from what is
saved; it never shows the password. Leave the password empty to keep the stored one,
but only while the servers, ports, address and authserv-id stay exactly as saved: if
any of them changes, the page asks for the password again and checks and saves
nothing, so a stored password is never sent to a new server.

The mail vault holds two secrets, one per side, each a JSON document written in one
call (IMAP first, then SMTP), so a side is never half-saved:

| Secret | Value |
| --- | --- |
| `dbr-mail-smtp` | `host`, `port` (587 or 465), `username` (the mailbox address), `password` (its app password) |
| `dbr-mail-imap` | `host`, `port` (993), `username`, `password` and `authserv_id`, the authserv-id of the provider's receiving server (see below) |

A save that keeps the password writes both documents again with the stored
password. Each run checks the document it reads with the same rules as the
environment variables; a missing, unparsable or partial document means that side is
not set up (no transport), and the run names the secret and the error's type, never
its content. If Key Vault still holds a deleted copy of a secret (purge protection
keeps one for the soft-delete period), the page recovers it and saves again; if that
does not work yet, it says to try again in a minute.

The web UI's identity has Key Vault Secrets Officer on this vault only, so it can save
them (and recover a deleted one) without any right on the main vault; the jobs'
identity has Key Vault Secrets User on it. Terraform creates the vault and the two
roles and never a secret, so no mail value is in Terraform state, a workflow, the image
or the repo.

Each job run reads the settings from the vault with the job's managed identity
(`DBR_MAIL_VAULT_URI` tells it where), so a saved mailbox is used by the next run: no
Terraform apply and no GitHub variable is needed. The main job (`dbr run`) reads only
`dbr-mail-smtp`, and only while sending is on: with sending off it does not open the
mail vault at all, so a vault it cannot read does not stop the run. The inbox job
(`dbr inbox`) reads only `dbr-mail-imap`, never the SMTP document. Until a mailbox is
saved, the job sends nothing and the inbox job reads nothing and exits cleanly. Sending
still needs the send gate (both keys), which stays off.

**What the split does not do.** Both jobs run as one identity, which holds Key Vault
Secrets User on the whole mail vault, so the inbox job's identity could read
`dbr-mail-smtp` too. The inbox job does not ask for it, but that is kept in code only
(`dbr.mail.vault.load_mail_settings`, tested), not by Azure. And with Gmail the same
app password is used on both sides, so the IMAP document holds the very password that
sends mail anyway. The split keeps the inbox code from handling the SMTP settings; it
is not a security boundary.

The main job's check (`dbr scheduled`) reads the inbox once a UTC day while the
schedule is weekly or monthly. To have it read now, press **Read the inbox** on the
web UI's **Run** page (it starts within 15 minutes), or start the inbox job by hand:

```bash
az containerapp job start --name caj-kdcllc-dbr-inbox-prod \
  --resource-group rg-kdcllc-dbr-aca-prod --query name -o tsv
```

On your own computer there is no mail vault: set the `DBR_SMTP_*` and `DBR_IMAP_*`
variables instead (see `.env.example`); the Mailbox page then says so and saves
nothing. Variables always win: a side whose host is set in the environment
(`DBR_SMTP_HOST` or `DBR_IMAP_HOST`) is taken from the environment as a whole, never
mixed with vault values.

### On an existing deployment: adding the mail vault

Run these once, in this order, after this change is merged:

1. `scripts/setup-azure.sh` again (yours: it changes what the pipeline may grant). It
   replaces the pipeline's RBAC administrator assignment with one whose condition also
   allows Key Vault Secrets Officer; without it, the next step fails at the web UI's
   role. Dry run first with `--dry-run`.
2. **Terraform Key Vaults**: creates `kv-kdcllc-dbr-mail-prod` and the two roles.
3. **Terraform Container Apps**: passes `DBR_MAIL_VAULT_URI` to both jobs, drops the
   old Key Vault references for mail and creates the inbox job if it did not exist.
4. **Terraform Web**: passes `DBR_MAIL_VAULT_URI` and `AZURE_CLIENT_ID` to the web UI.
5. **Image**, if the merge did not already start one, so the apps run the new code.
6. Save the mailbox on the Mailbox page. A new role can take a few minutes to reach
   Key Vault; if the page says the vault could not be read, wait and try again.

The `MAIL_SECRETS_READY` GitHub variable is no longer read; you may delete it. Mail
secrets you added by hand to `kv-kdcllc-dbr-prod` are no longer read either; delete
them there once the Mailbox page has saved the mailbox (purge protection keeps them
recoverable for the soft-delete period).

### Using a Gmail mailbox

The broker mailbox can be a new Gmail account kept only for this. These steps are
yours, because they create an account and change its security:

1. Create a new Gmail account for broker mail only. Don't use your own mailbox.
2. Turn on 2-Step Verification for it (Google Account, Security).
3. Make an app password (Google Account, Security, App passwords). Google shows it
   once, as four groups of letters.
4. IMAP is on for new Gmail accounts. If Gmail's settings still show an IMAP switch
   (Settings, Forwarding and POP/IMAP), turn it on.

Then, on the web UI's **Settings, Mailbox** page:

5. Choose **Gmail** (`smtp.gmail.com` port 587, `imap.gmail.com` port 993,
   authserv-id `mx.google.com`), enter the new Gmail address and the app password
   (the page removes the spaces), and keep **Also use this address as the household's
   reply address** ticked. Gmail replaces a From address that isn't the signed-in
   account, so requests must go out from that address; the box sets the household's
   `contact_email` to it (you can also change it on **Settings, Household**).
6. Press **Check and save**. If the check fails with `SMTPAuthenticationError` or
   `IMAP4.error`, the app password or the address is wrong, or 2-Step Verification is
   off.
7. Check the authserv-id: send the new address a mail from another account, open it
   in Gmail, choose **Show original**, and confirm the top `Authentication-Results:`
   line starts with `mx.google.com`. Then do the forged-header test described below.

Two things to know about Gmail. The inbox job reads only the Inbox folder, so a
broker reply that Gmail puts in Spam isn't read; look in Spam now and then and mark
broker mail as not spam. And a new account that sends many similar mails at once can
be held by Google, so the first sends should go out a few at a time.

The authserv-id (`authserv_id` in `dbr-mail-imap`) is not really a secret, but it is
kept in the mail vault with the rest so one place holds the mailbox settings. It is the authserv-id the mailbox
provider's receiving server puts
first in its `Authentication-Results` header (look at the raw source of any received
mail). The inbox trusts SPF, DKIM and DMARC verdicts only from that server, and only
from the topmost `Authentication-Results` header of a mail. **Without an authserv-id
no mail is authenticated:** every broker reply
is recorded as unverified, a "removed" reply never counts as confirmed and no
confirmation link is opened. The Mailbox page requires one for **Other**.

Before relying on it, check that the provider meets RFC 8601 section 5: it must add its
own `Authentication-Results` header to every incoming mail, at the top, and must remove
any incoming `Authentication-Results` header that already carries its authserv-id. A
provider that does not strip them lets a sender forge a pass. Send a
test mail with a hand-written `Authentication-Results: <your authserv-id>; dmarc=pass`
header from an outside account and look at the raw source: that header must be gone.

The job gets `AZURE_OPENAI_ENDPOINT` and the deployment name from the `openai` stack.
Broker replies the rules cannot place (subject and up to 4,000 characters of text) are
sent to the owner's Azure OpenAI deployment for classification.

## Schedule and run now

The main job `caj-kdcllc-dbr-prod` runs `dbr scheduled` every 15 minutes
(`cron_expression = "*/15 * * * *"` in `resources/container-apps/envs/prod.tfvars`).
Each check reads the household's settings file on the data share,
`/data/state/settings/<household id>.yaml`, which the web UI's **Run** page writes, so
neither the schedule nor a request needs a Terraform change. Each check, in this order:

1. drops a request that has waited more than two hours, or one dated more than five
   minutes ahead of the job's clock (not valid), with a one-line note;
2. reads the inbox, when the Run page asked for it, or when the schedule is weekly or
   monthly and today's (UTC) read has not started yet; skipped, with a note, when no
   mailbox is configured;
3. runs a cycle, when the Run page asked for one, or when the schedule is due.

The schedule:

- **Off** (the default, and while no settings file exists): nothing runs by itself.
- **Weekly**: the inbox is read once a UTC day, and a cycle runs at the first check at
  least 7 days (UTC dates) after the last cycle started.
- **Monthly**: the same with 30 days (a fixed count, not a calendar month).

**A request is honoured even when the schedule is off**: you asked for it explicitly
by pressing the button, so "off" means only that nothing runs by itself.

The page's **Start a cycle** and **Read the inbox** only write a request time
(`run_requested_at`, `inbox_requested_at`) into the settings file, at most once in 10
minutes each and never over a request that is still waiting. The page says "Starts
within 15 minutes" and shows a waiting request as "requested at ..., waiting for the
next check". Before running anything, the check claims its work: it records the start
times and clears the requests it honours in one write, holding a lock file next to the
settings file (`<household id>.yaml.lock`, created exclusively, so it works on the SMB
share where `flock` does not; a lock older than 60 seconds is taken over as left by a
killed run). Work whose start time or request changed since the check's first read was
claimed by another check and is dropped, so two overlapping checks never run the same
cycle. If that write fails, nothing runs, so it can never fall into repeating work
every 15 minutes. After each step the check records when it ended and its exit code,
also when the step failed; an inbox step that raises is reported by its error's class
name and the cycle still runs. The Run page shows "finished at ..., exit code ...", or
"did not finish" when no end was recorded within the job's one-hour timeout. Only one
inbox read runs at a time per household (`/data/state/inbox/<household id>.lock`): a
`dbr inbox` started while another read holds it says so in one line and exits 0.

**The web UI starts no job and holds no Azure role on the jobs.** Azure's job start
accepts an execution-template override, so any identity allowed to start a job could
run any container as the job's identity, which reads the mail vault and the data
share. The web UI's identity is kept out of that: a compromise of the web app gets the
web app's own rights (the settings file, the household file, the mailbox settings) and
no more. Nothing typed on the page is stored or reaches a job.

**A scheduled cycle visits no broker site** while the bundled search flows
(`src/dbr/catalog/search_flows.yaml`) are empty: every broker is recorded as
`no_flow`. A flow is added only after it is captured and verified against that
broker's live site, and only with your yes. Sending stays off either way.

**Cost (an estimate).** A check every 15 minutes is about 96 job runs a day, roughly
2,900 a month. Most find nothing to do and exit within seconds (start-up of the image
included, well under a minute). At the job's 0.5 vCPU and 1 GiB, about 30 seconds a
run comes to some 45,000 vCPU-seconds and 90,000 GiB-seconds a month for a household
this size, within the Container Apps consumption plan's free monthly grant (180,000
vCPU-seconds and 360,000 GiB-seconds per subscription at the time of writing, shared
with the web UI and anything else in the subscription), leaving the cycles themselves
the main cost. Check your own usage in Cost Management; the monitoring
stack's budget alert still applies.

To start the main job by hand instead (it then runs only what is due or requested):

```bash
az containerapp job start --name caj-kdcllc-dbr-prod \
  --resource-group rg-kdcllc-dbr-aca-prod --query name -o tsv
```

The job's log shows ids, dates and counts only, for example
`household my-family · schedule weekly`, `inbox: not due (already read today)`,
`cycle: not due; next on or after 2026-12-22` and, after a cycle or an inbox read,
`Sending: off (Azure switch off; your switch off)`. To run only
`dbr check` once, start the job with `--args check` and the image, container name, CPU
and memory as in [Alerts and budget](#alerts-and-budget).

### On an existing deployment: adding the schedule and run requests

Run these once, in this order, after this change is merged:

1. **Image**, if the merge did not already start one, so the app and both jobs run this
   commit's code (`dbr scheduled` and the Run page).
2. **Terraform Container Apps**: switches the main job to `dbr scheduled` on a
   15-minute cron. Changing a job's trigger from manual to scheduled makes Terraform
   **replace** `caj-kdcllc-dbr-prod` (the plan shows it); the new job starts on
   `dbr:latest`.
3. **Terraform Web**: only a comment changed in that stack; apply it if you want state
   and code to match. It grants nothing on the jobs.
4. Open the Run page and pick a schedule (it is off until you do), or press a button
   and watch the request clear within 15 minutes.

`scripts/setup-azure.sh` does not need to be run again for this change.

## The send gate

Nothing is sent, and no broker confirmation link is opened, until **both** keys are on.
Either key alone does nothing.

| Key | Where | Who changes it |
|-----|-------|----------------|
| Azure switch | `DBR_SENDING_ENABLED` of the main job (`resources/container-apps/main.tf`) and of the web app (`resources/web`, so its pages show the truth) | The owner, with a reviewed Terraform apply. It stays `"false"` in this repo, and tests fail if it changes. |
| Your switch | `sending_requested` in the household's settings file (`<data dir>/settings/<household id>.yaml`) | The owner, on the web UI's **Sending** page: on only after ticking "I have read the letter previews above" (the page shows every letter the next cycle would send); off at any time. |

Every run combines them in one place (`dbr.gate`): `dbr check`, `dbr run`, `dbr inbox`
and `dbr scheduled` print `Sending: off (Azure switch off)`, `Sending: off (your switch
off)` or `Sending: on`. Your switch also reads off while the settings file cannot be
read or holds a choice that is not valid, and it is turned off again whenever you change
the brokers or the letter wording, so the letters you approved are the ones that go.

Turning your switch on stores a fingerprint of the letters you read
(`sending_fingerprint`: a hash of every letter, from the household file, the catalog,
your broker choices and wording; never the letters themselves). The page checks it again
under the settings lock, so a save that lands between loading the page and pressing the
button refuses the turn-on. Every run compares it with the letters it would write now:
after a family edit, a change of the household's state, or a new catalog, sending is held
with `Sending: off (letters changed since you turned sending on; read the new previews)`
until you read the Sending page again and turn your switch on.

A running cycle or inbox read checks the gate again before each request and each
confirmation link (re-reading the settings file and `DBR_SENDING_ENABLED`, at most a few
seconds old), so turning your switch off holds the rest of a cycle that is already
running.

The web app and the jobs read the broker catalog from the same setting,
`DBR_CATALOG_FILE` (unset: the catalog bundled in the image), so the previews and the
fingerprint are made from the catalog a cycle uses.

**Turning the Azure switch on later** is the owner's decision, made once the letter
previews, the catalog's contact channels and the verified search flows are what you
want. It is a change to this repository's Terraform (`DBR_SENDING_ENABLED = "true"` in
`resources/container-apps/main.tf` and `resources/web/main.tf`, with the guard tests in
`tests/test_infra.py` changed in the same reviewed pull request), then **Terraform
Container Apps** and **Terraform Web** run from GitHub, each waiting for your approval
in the `prod` environment. No agent session applies it. Until then, turning your switch
on has no effect, and the Sending page says so. To stop sending at once, turn your
switch off on the Sending page: a running cycle reads it before its next request, and
every later run reads it too.

### On an existing deployment: adding the sending switch, brokers and letters

Nothing to apply in Terraform. Run **Image** (if the merge did not already start it) so
the app and the job run this code. The new settings start safe: your switch off, every
broker on, no own words. Then read the Sending page, choose brokers and wording under
Settings, and leave your switch off until you want it on.

## Web UI

`ca-kdcllc-dbr-web-prod` serves `dbr web` from the same image, next to the job: the
overview, family, brokers, inbox, history, settings, run and sending pages (see the
README). It never starts a job, sends, searches, opens links or changes the Azure switch
(`DBR_SENDING_ENABLED` is `false` here too, and the pages only show it); its Run page
only writes requests for the main job's next check (see
[Schedule and run now](#schedule-and-run-now)), and its Sending page only sets the
household's own key of the [send gate](#the-send-gate). It scales to zero: when nobody has
looked for a while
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
registry, Key Vault Secrets User on each of its three secrets (scoped to the secret,
not the vault) and Key Vault Secrets Officer on the mail vault, where the Mailbox page
saves the mailbox settings. It holds no role on either job and shares nothing with the
job's identity.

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
- **Turning sending on** needs both keys of the [send gate](#the-send-gate); the Azure
  switch is not changed from the web UI.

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
