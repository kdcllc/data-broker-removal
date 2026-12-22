#!/usr/bin/env bash
# One-time Azure and GitHub setup for data-broker-removal. Idempotent.
# Needs: az, gh (2.4.0 is enough), jq, openssl. Prints names, never secret values.
set -euo pipefail
umask 077

REPO="kdcllc/data-broker-removal"
ORG="kdcllc"
APP="dbr"
ENVIRONMENT="prod"
LOCATION="eastus"
STATE_RG=""
STATE_ACCOUNT=""
STATE_CONTAINER="tfstate"
OIDC_APP=""
ACR_NAME=""
DRY=0
YES=0
RETRIES="${SETUP_RETRIES:-12}"
RETRY_SLEEP="${SETUP_RETRY_SLEEP:-10}"

usage() {
  cat <<USAGE
Usage: scripts/setup-azure.sh [options]

Creates the Terraform state storage, the pipeline identity (OIDC, no client
secret), its roles, and the GitHub environment, secrets and variables.

  --repo OWNER/NAME        GitHub repository (default ${REPO})
  --org NAME               organization in resource names (default ${ORG})
  --app NAME               application in resource names (default ${APP})
  --environment NAME       environment (default ${ENVIRONMENT})
  --location NAME          Azure region (default ${LOCATION})
  --state-rg NAME          state resource group (default rg-<org>-tfstate-<env>)
  --state-account NAME     state storage account (default st<org>tfstate<env>)
  --state-container NAME   state container (default ${STATE_CONTAINER})
  --oidc-app NAME          app registration (default tf-oidc-github-<org>-data-broker-removal)
  --acr-name NAME          registry name for ACR_NAME (default acr<org><app><env>)
  --yes                    do not ask for confirmation
  --dry-run                print each change, make none
  -h, --help               show this help

ALERT_EMAIL (environment variable) is the alert address; otherwise it is asked.
USAGE
}

redact() { sed -E 's/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/<id>/g'; }
die() { printf 'error: %s\n' "$*" | redact >&2; exit 1; }
say() { printf '%s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:?--repo needs a value}"; shift 2 ;;
    --org) ORG="${2:?--org needs a value}"; shift 2 ;;
    --app) APP="${2:?--app needs a value}"; shift 2 ;;
    --environment) ENVIRONMENT="${2:?--environment needs a value}"; shift 2 ;;
    --location) LOCATION="${2:?--location needs a value}"; shift 2 ;;
    --state-rg) STATE_RG="${2:?--state-rg needs a value}"; shift 2 ;;
    --state-account) STATE_ACCOUNT="${2:?--state-account needs a value}"; shift 2 ;;
    --state-container) STATE_CONTAINER="${2:?--state-container needs a value}"; shift 2 ;;
    --oidc-app) OIDC_APP="${2:?--oidc-app needs a value}"; shift 2 ;;
    --acr-name) ACR_NAME="${2:?--acr-name needs a value}"; shift 2 ;;
    --yes) YES=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

STATE_RG="${STATE_RG:-rg-${ORG}-tfstate-${ENVIRONMENT}}"
STATE_ACCOUNT="${STATE_ACCOUNT:-st${ORG}tfstate${ENVIRONMENT}}"
OIDC_APP="${OIDC_APP:-tf-oidc-github-${ORG}-data-broker-removal}"
ACR_NAME="${ACR_NAME:-acr${ORG}${APP}${ENVIRONMENT}}"

for tool in az gh jq openssl; do
  command -v "${tool}" >/dev/null 2>&1 || die "${tool} is required"
done
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

# az and gh keep their output but have every GUID removed from error text.
az() {
  local e rc=0
  e="$(mktemp "${TMP}/err.XXXXXX")"
  command az "$@" 2>"${e}" || rc=$?
  redact <"${e}" >&2
  rm -f "${e}"
  return "${rc}"
}
gh() {
  local e rc=0
  e="$(mktemp "${TMP}/err.XXXXXX")"
  command gh "$@" 2>"${e}" || rc=$?
  redact <"${e}" >&2
  rm -f "${e}"
  return "${rc}"
}
az account show >/dev/null 2>&1 || die "not signed in to az: run az login"
gh auth status >/dev/null 2>&1 || die "not signed in to gh: run gh auth login"

# change DESCRIPTION CMD...: runs CMD, or only prints DESCRIPTION in dry-run.
change() {
  local desc="$1"; shift
  if [ "${DRY}" = 1 ]; then say "[dry-run] ${desc}"; else say "${desc}"; "$@"; fi
}
# change_stdin DESCRIPTION DATA CMD...: same, DATA goes to CMD's stdin.
change_stdin() {
  local desc="$1" data="$2"; shift 2
  if [ "${DRY}" = 1 ]; then say "[dry-run] ${desc}"; else say "${desc}"; printf '%s' "${data}" | "$@"; fi
}
# set -e does not apply inside a function run by retry: every command that can fail needs "|| return 1".
retry() {
  local n=0 err="${TMP}/retry.err"
  until "$@" 2>"${err}"; do
    n=$((n + 1))
    if [ "${n}" -ge "${RETRIES}" ]; then
      redact <"${err}" >&2
      return 1
    fi
    printf 'waiting for Azure to catch up (attempt %s of %s)\n' "${n}" "${RETRIES}" >&2
    sleep "${RETRY_SLEEP}"
  done
}

SUB_NAME="$(az account show --query name -o tsv)"
SUB_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"
SUB_SCOPE="/subscriptions/${SUB_ID}"

say "Subscription: ${SUB_NAME}"
say "Repository:   ${REPO}"
say "Environment:  ${ENVIRONMENT}"
if [ "${YES}" != 1 ] && [ "${DRY}" != 1 ]; then
  [ -t 0 ] || die "confirmation needs a terminal: use --yes"
  read -r -p "Make these changes? Type yes to continue: " answer
  [ "${answer}" = "yes" ] || die "not confirmed"
fi

# ---------------------------------------------------------------- state
say "== Terraform state"
if [ "$(az group exists --name "${STATE_RG}")" != "true" ]; then
  change "create resource group ${STATE_RG}" \
    az group create --name "${STATE_RG}" --location "${LOCATION}" --output none
fi

ACCOUNT_EXISTS=0
if az storage account show --name "${STATE_ACCOUNT}" --resource-group "${STATE_RG}" >/dev/null 2>&1; then
  ACCOUNT_EXISTS=1
else
  available="$(az storage account check-name --name "${STATE_ACCOUNT}" --query nameAvailable -o tsv)"
  [ "${available}" = "true" ] || die "storage account name ${STATE_ACCOUNT} is taken by someone else: choose another with --state-account"
  change "create storage account ${STATE_ACCOUNT}" \
    az storage account create --name "${STATE_ACCOUNT}" --resource-group "${STATE_RG}" \
      --location "${LOCATION}" --sku Standard_LRS --kind StorageV2 \
      --min-tls-version TLS1_2 --allow-shared-key-access false \
      --allow-blob-public-access false --output none
  [ "${DRY}" = 1 ] || ACCOUNT_EXISTS=1
fi

if [ "${ACCOUNT_EXISTS}" = 1 ]; then
  props="$(az storage account show --name "${STATE_ACCOUNT}" --resource-group "${STATE_RG}" \
    --query '[minimumTlsVersion, allowSharedKeyAccess, allowBlobPublicAccess]' -o tsv | tr '\t\n' '  ')"
  if [ "${props}" != "TLS1_2 False False " ] && [ "${props}" != "TLS1_2 false false " ]; then
    change "harden storage account ${STATE_ACCOUNT}" \
      az storage account update --name "${STATE_ACCOUNT}" --resource-group "${STATE_RG}" \
        --min-tls-version TLS1_2 --allow-shared-key-access false \
        --allow-blob-public-access false --output none
  fi
  blob="$(az storage account blob-service-properties show --account-name "${STATE_ACCOUNT}" \
    --resource-group "${STATE_RG}" \
    --query '[isVersioningEnabled, deleteRetentionPolicy.enabled, deleteRetentionPolicy.days]' -o tsv | tr '\t\n' '  ')"
  if [ "${blob}" != "True True 14 " ] && [ "${blob}" != "true true 14 " ]; then
    change "enable versioning and 14-day blob soft delete" \
      az storage account blob-service-properties update --account-name "${STATE_ACCOUNT}" \
        --resource-group "${STATE_RG}" --enable-versioning true \
        --enable-delete-retention true --delete-retention-days 14 --output none
  fi
  if ! az storage container-rm show --storage-account "${STATE_ACCOUNT}" --resource-group "${STATE_RG}" \
      --name "${STATE_CONTAINER}" >/dev/null 2>&1; then
    change "create state container ${STATE_CONTAINER}" \
      az storage container-rm create --storage-account "${STATE_ACCOUNT}" \
        --resource-group "${STATE_RG}" --name "${STATE_CONTAINER}" --output none
  fi
else
  say "[dry-run] enable versioning and 14-day blob soft delete"
  say "[dry-run] create state container ${STATE_CONTAINER}"
fi
CONTAINER_SCOPE="${SUB_SCOPE}/resourceGroups/${STATE_RG}/providers/Microsoft.Storage/storageAccounts/${STATE_ACCOUNT}/blobServices/default/containers/${STATE_CONTAINER}"

# ensure_sp APPID: prints the service principal id, creating it only if missing.
ensure_sp() {
  local id
  id="$(az ad sp list --filter "appId eq '$1'" --query '[0].id' -o tsv)" || return 1
  if [ -z "${id}" ]; then id="$(az ad sp create --id "$1" --query id -o tsv)" || return 1; fi; [ -n "${id}" ] || return 1
  printf '%s' "${id}"
}

# ------------------------------------------------------ pipeline identity
say "== Pipeline identity ${OIDC_APP}"
APP_ID="$(az ad app list --filter "displayName eq '${OIDC_APP}'" --query '[0].appId' -o tsv)"
if [ -z "${APP_ID}" ]; then
  if [ "${DRY}" = 1 ]; then
    say "[dry-run] create app registration ${OIDC_APP}"
  else
    say "create app registration ${OIDC_APP}"
    APP_ID="$(az ad app create --display-name "${OIDC_APP}" --sign-in-audience AzureADMyOrg --query appId -o tsv)"
  fi
fi
SP_ID=""
if [ -n "${APP_ID}" ]; then
  SP_ID="$(retry az ad sp list --filter "appId eq '${APP_ID}'" --query '[0].id' -o tsv)"
fi
if [ -z "${SP_ID}" ]; then
  if [ "${DRY}" = 1 ]; then
    say "[dry-run] create service principal for ${OIDC_APP}"
  else
    say "create service principal for ${OIDC_APP}"
    SP_ID="$(retry ensure_sp "${APP_ID}")"
  fi
fi

# Subject: GitHub issues immutable subjects for new repositories.
sub_cfg="$(gh api "repos/${REPO}/actions/oidc/customization/sub")"
[ "$(jq -r '.use_default // false' <<<"${sub_cfg}")" = "true" ] \
  || die "the repository's OIDC subject is customized (use_default is false); reset it first"
if [ "$(jq -r '.use_immutable_subject // false' <<<"${sub_cfg}")" = "true" ]; then
  prefix="$(jq -r '.sub_claim_prefix // empty' <<<"${sub_cfg}")"
  [ -n "${prefix}" ] || die "use_immutable_subject is true but sub_claim_prefix is empty"
  SUBJECT="${prefix}:environment:${ENVIRONMENT}"
else
  SUBJECT="repo:${REPO}:environment:${ENVIRONMENT}"
fi
say "federated subject: ${SUBJECT}"
CRED_NAME="github-${ENVIRONMENT}"
jq -n --arg n "${CRED_NAME}" --arg s "${SUBJECT}" \
  '{name:$n, issuer:"https://token.actions.githubusercontent.com", subject:$s, audiences:["api://AzureADTokenExchange"]}' \
  >"${TMP}/fedcred.json"
jq 'del(.name)' "${TMP}/fedcred.json" >"${TMP}/fedcred-update.json"

# fedcred_state: none, same or differ (by subject).
fedcred_state() {
  az ad app federated-credential list --id "${APP_ID}" -o json \
    | jq -r --arg n "${CRED_NAME}" --arg s "${SUBJECT}" \
      '[.[]|select(.name==$n)] | if length==0 then "none" elif .[0].subject==$s then "same" else "differ" end'
}
# put_fedcred: creates or updates the credential; safe to repeat.
put_fedcred() {
  local st
  st="$(fedcred_state)" || return 1
  case "${st}" in
    none)
      say "create federated credential ${CRED_NAME}"
      az ad app federated-credential create --id "${APP_ID}" --parameters "@${TMP}/fedcred.json" --output none ;;
    differ)
      say "update federated credential ${CRED_NAME} to the current subject"
      az ad app federated-credential update --id "${APP_ID}" --federated-credential-id "${CRED_NAME}" \
        --parameters "@${TMP}/fedcred-update.json" --output none ;;
    *) say "federated credential ${CRED_NAME}: already right" ;;
  esac
}
if [ "${DRY}" = 1 ]; then
  st="none"
  [ -z "${APP_ID}" ] || st="$(retry fedcred_state)"
  say "[dry-run] federated credential ${CRED_NAME}: ${st}"
else
  retry put_fedcred
fi

# ------------------------------------------------------------------ roles
role_id() {
  local id
  id="$(az role definition list --name "$1" --query '[0].name' -o tsv)"
  [ -n "${id}" ] || die "role not found: $1"
  printf '%s' "${id}"
}

# ensure_role ROLE SCOPE [CONDITION]
ensure_role() {
  local role="$1" scope="$2" condition="${3:-}" rid existing="" a_id a_cond a_ver
  rid="$(role_id "${role}")"
  if [ -n "${SP_ID}" ]; then
    existing="$(retry az role assignment list --assignee-object-id "${SP_ID}" --fill-principal-name false --role "${rid}" --scope "${scope}" -o json \
      | jq -c --arg s "${scope}" '[.[]|select((.scope|ascii_downcase)==($s|ascii_downcase))]|.[0] // empty')"
  fi
  if [ -n "${existing}" ]; then
    a_id="$(jq -r '.id' <<<"${existing}")"
    a_cond="$(jq -r '.condition // ""' <<<"${existing}")"
    a_ver="$(jq -r '.conditionVersion // ""' <<<"${existing}")"
    if [ "${a_cond}" = "${condition}" ] && { [ -z "${condition}" ] || [ "${a_ver}" = "2.0" ]; }; then
      say "role ${role}: already assigned"
      return 0
    fi
    change "role ${role}: remove assignment with a different condition" \
      az role assignment delete --ids "${a_id}"
  fi
  if [ -n "${condition}" ]; then
    change "role ${role}: assign with condition" \
      retry az role assignment create --assignee-object-id "${SP_ID}" \
        --assignee-principal-type ServicePrincipal --role "${rid}" --scope "${scope}" \
        --condition "${condition}" --condition-version 2.0 --output none
  else
    change "role ${role}: assign" \
      retry az role assignment create --assignee-object-id "${SP_ID}" \
        --assignee-principal-type ServicePrincipal --role "${rid}" --scope "${scope}" --output none
  fi
}

say "== Roles"
ids=""
# Key Vault Secrets Officer is for the web UI's identity on the mail vault (it saves the
# mailbox settings) and the job's identity on the mail vault's dbr-mail-oauth secret
# only (a job writes back a refreshed Outlook.com sign-in token); the key-vaults stack
# grants it nowhere else.
for r in "AcrPull" "AcrPush" "Key Vault Secrets User" "Key Vault Secrets Officer" "Cognitive Services OpenAI User"; do
  ids="${ids:+${ids},}$(role_id "${r}")"
done
CONDITION="((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR (@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${ids}})) AND ((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR (@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${ids}}))"
ensure_role "Storage Blob Data Contributor" "${CONTAINER_SCOPE}"
ensure_role "Contributor" "${SUB_SCOPE}"
ensure_role "Role Based Access Control Administrator" "${SUB_SCOPE}" "${CONDITION}"

# ----------------------------------------------------------------- GitHub
say "== GitHub ${REPO}"
GH_OUT=""
# gh_read PATH: sets GH_OUT and returns 0; returns 1 only for a 404; any other
# failure stops the script (this runs in the main shell, never in $(...)).
gh_read() {
  local out
  if out="$(gh api "$1" 2>&1)"; then GH_OUT="${out}"; return 0; fi
  GH_OUT=""
  case "${out}" in
    *"HTTP 404"*) return 1 ;;
    *) die "gh api $1 failed: ${out}" ;;
  esac
}

GH_USER_ID="$(gh api user --jq .id)"
REPO_ID="$(gh api "repos/${REPO}" --jq .id)"
ENV_PATH="repos/${REPO}/environments/${ENVIRONMENT}"

env_ok=0
if gh_read "${ENV_PATH}"; then
  env_json="${GH_OUT}"
  if [ "$(jq -r --argjson u "${GH_USER_ID}" '
      [.protection_rules[]?|select(.type=="required_reviewers")
        |select(.prevent_self_review==false)
        |select([.reviewers[]?.reviewer.id]|index($u))]|length' <<<"${env_json}")" != 0 ] \
     && [ "$(jq -r '.deployment_branch_policy.custom_branch_policies // false' <<<"${env_json}")" = "true" ]; then
    env_ok=1
  fi
fi
if [ "${env_ok}" = 0 ]; then
  body="$(jq -n --argjson u "${GH_USER_ID}" \
    '{reviewers:[{type:"User",id:$u}], prevent_self_review:false,
      deployment_branch_policy:{protected_branches:false, custom_branch_policies:true}}')"
  change_stdin "create or update environment ${ENVIRONMENT} (reviewer: you, branch policy)" "${body}" \
    gh api -X PUT "${ENV_PATH}" --input - --silent
fi
policies='{}'
if gh_read "${ENV_PATH}/deployment-branch-policies"; then policies="${GH_OUT}"; fi
if [ "$(jq -r '[.branch_policies[]?|select(.name=="main")]|length' <<<"${policies}")" = 0 ]; then
  change "allow deployments only from branch main" \
    gh api -X POST "${ENV_PATH}/deployment-branch-policies" -f name=main --silent
fi
if [ "${DRY}" != 1 ]; then
  env_json="$(gh api "${ENV_PATH}")"
  policies="$(gh api "${ENV_PATH}/deployment-branch-policies")"
  jq -e --argjson u "${GH_USER_ID}" '
    ([.protection_rules[]?|select(.type=="required_reviewers")
      |select(.prevent_self_review==false)|select([.reviewers[]?.reviewer.id]|index($u))]|length) > 0
    and .deployment_branch_policy.custom_branch_policies == true' <<<"${env_json}" >/dev/null \
    || die "environment ${ENVIRONMENT}: reviewer or branch policy is not in place"
  jq -e '[.branch_policies[].name]==["main"]' <<<"${policies}" >/dev/null \
    || die "environment ${ENVIRONMENT}: deployments must be allowed from branch main only"
  say "environment ${ENVIRONMENT}: reviewer and branch policy verified"
fi

# set_secret NAME VALUE: value goes through stdin only.
set_secret() {
  change_stdin "set environment secret $1" "$2" gh secret set "$1" --env "${ENVIRONMENT}" --repo "${REPO}"
}
# ensure_var PATH NAME VALUE MODE (MODE: set = enforce, absent = only create)
ensure_var() {
  local vpath="$1" name="$2" value="$3" mode="$4" cur
  if gh_read "${vpath}/${name}"; then
    cur="$(jq -r '.value' <<<"${GH_OUT}")"
    if [ "${mode}" = "absent" ] || [ "${cur}" = "${value}" ]; then
      say "variable ${name}: already set"
      return 0
    fi
    change "update variable ${name}" gh api -X PATCH "${vpath}/${name}" -f name="${name}" -f value="${value}" --silent
  else
    change "create variable ${name}" gh api -X POST "${vpath}" -f name="${name}" -f value="${value}" --silent
  fi
}

# Secrets come after the reviewer and branch policy.
set_secret AZURE_CLIENT_ID "${APP_ID:-dry-run}"
set_secret AZURE_TENANT_ID "${TENANT_ID}"
set_secret AZURE_SUBSCRIPTION_ID "${SUB_ID}"

alert="${ALERT_EMAIL:-}"
if [ -z "${alert}" ]; then
  if gh secret list --env "${ENVIRONMENT}" --repo "${REPO}" 2>/dev/null | cut -f1 | grep -qx ALERT_EMAIL; then
    say "environment secret ALERT_EMAIL: kept"
  elif [ "${DRY}" = 1 ]; then
    say "[dry-run] would ask for the alert address and set ALERT_EMAIL"
  else
    [ -t 0 ] || die "ALERT_EMAIL is needed: set the ALERT_EMAIL environment variable (no terminal to ask on)"
    read -r -p "Alert email address: " alert
    [ -n "${alert}" ] || die "ALERT_EMAIL is required"
  fi
fi
[ -z "${alert}" ] || set_secret ALERT_EMAIL "${alert}"

ENV_VARS="repositories/${REPO_ID}/environments/${ENVIRONMENT}/variables"
ensure_var "${ENV_VARS}" ACR_NAME "${ACR_NAME}" set
ensure_var "${ENV_VARS}" WEB_SECRETS_READY false absent
# The owner sets it to true after the first Outlook.com sign-in (docs/DEPLOY.md).
ensure_var "${ENV_VARS}" MAIL_OAUTH_READY false absent
# The owner sets it to true after adding the Tavily key secret dbr-tavily-key.
ensure_var "${ENV_VARS}" SEARCH_KEY_READY false absent
REPO_VARS="repos/${REPO}/actions/variables"
ensure_var "${REPO_VARS}" TFSTATE_RESOURCE_GROUP "${STATE_RG}" set
ensure_var "${REPO_VARS}" TFSTATE_STORAGE_ACCOUNT "${STATE_ACCOUNT}" set
ensure_var "${REPO_VARS}" TFSTATE_CONTAINER "${STATE_CONTAINER}" set
ensure_var "${REPO_VARS}" AZURE_DEPLOY_ENABLED true set

cat <<ORDER

Setup finished. Deploy by running each GitHub workflow from main and approving
it as the ${ENVIRONMENT} reviewer, in this order:
  1. Terraform Identity, then Terraform Observability
  2. Terraform Key Vaults, Terraform Container Registry, Terraform Storage, Terraform OpenAI
  3. Image (pushes the dbr image)
  4. Terraform Container Apps
  5. Terraform Monitoring
  6. scripts/setup-web-auth.sh
  7. Terraform Key Vaults again (the web secrets are now ready)
  8. Terraform Web
  9. Save the broker mailbox on the web UI's Mailbox page
ORDER
