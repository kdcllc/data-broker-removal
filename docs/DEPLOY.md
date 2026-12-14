# Deploying to Azure

The agent runs as one Azure Container Apps job. Terraform builds it from six domain
stacks under `resources/`, each with its own state file and workflow. Sending stays
off: the job's `DBR_SENDING_ENABLED` is fixed to `false`, and it runs `dbr check`
(reads your household file and the catalog, contacts no broker) until the browser
worker can search broker sites.

Everything below runs in **your** Azure subscription and GitHub repository settings.
No subscription, tenant or client ID is ever committed; they live in GitHub secrets.

## What gets created

| Stack | Resource group | Resources |
| --- | --- | --- |
| `identity` | `rg-kdcllc-dbr-id-prod` | `id-kdcllc-dbr-prod`, the job's managed identity |
| `observability` | `rg-kdcllc-dbr-obs-prod` | `log-kdcllc-dbr-prod`, Log Analytics with a 0.5 GB daily cap |
| `key-vaults` | `rg-kdcllc-dbr-kv-prod` | `kv-kdcllc-dbr-prod`, RBAC-only, purge protection; job can read secrets |
| `container-registry` | `rg-kdcllc-dbr-acr-prod` | `acrkdcllcdbrprod`, Basic, admin off; job pulls, pipeline pushes |
| `storage` | `rg-kdcllc-dbr-st-prod` | `stkdcllcdbrprod` with the `dbr-data` file share (your `/data`) |
| `container-apps` | `rg-kdcllc-dbr-aca-prod` | `cae-kdcllc-dbr-prod` environment and the `caj-kdcllc-dbr-prod` job |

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

## Deploy

Run each workflow from the **Actions** tab with `terraform_action: apply`, in this
order. A stack's plan fails until the stacks it reads from exist, which is expected.

1. Terraform Identity, Terraform Observability
2. Terraform Key Vaults, Terraform Container Registry, Terraform Storage
3. **Image** (builds and pushes `dbr:latest`)
4. Terraform Container Apps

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

## Tearing down

Run the same workflows with `terraform_action: destroy` and the `confirm_destroy`
box ticked, in reverse order. Key Vault purge protection keeps the vault name
reserved for the soft-delete period.
