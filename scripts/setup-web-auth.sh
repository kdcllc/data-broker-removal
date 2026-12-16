#!/usr/bin/env bash
# One-time sign-in setup for the web UI: app registration, owner assignment,
# Key Vault secrets and the GitHub variables. Idempotent. Prints names only.
# Needs: az, gh (2.4.0 is enough), jq, openssl.
set -euo pipefail
umask 077

REPO="kdcllc/data-broker-removal"
ORG="kdcllc"
APP="dbr"
ENVIRONMENT="prod"
AUTH_APP="dbr-web"
WEB_HOST="dbr.moedim.dev"
ROTATE=0
DRY=0
YES=0
RETRIES="${SETUP_RETRIES:-18}"
RETRY_SLEEP="${SETUP_RETRY_SLEEP:-10}"

usage() {
  cat <<USAGE
Usage: scripts/setup-web-auth.sh [options]

Run after Terraform Key Vaults has been applied.

  --repo OWNER/NAME        GitHub repository (default ${REPO})
  --org NAME               organization in resource names (default ${ORG})
  --app NAME               application in resource names (default ${APP})
  --environment NAME       environment (default ${ENVIRONMENT})
  --auth-app NAME          app registration name (default ${AUTH_APP})
  --web-host NAME          web UI host name for sign-in (default ${WEB_HOST})
  --rotate-client-secret   make a new client secret (default: keep the existing one)
  --yes                    do not ask for confirmation
  --dry-run                print each change, make none
  -h, --help               show this help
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
    --auth-app) AUTH_APP="${2:?--auth-app needs a value}"; shift 2 ;;
    --web-host) WEB_HOST="${2:?--web-host needs a value}"; shift 2 ;;
    --rotate-client-secret) ROTATE=1; shift ;;
    --yes) YES=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

VAULT="kv-${ORG}-${APP}-app-${ENVIRONMENT}"
APP_ROLE_DEFAULT="00000000-0000-0000-0000-000000000000"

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

change() {
  local desc="$1"; shift
  if [ "${DRY}" = 1 ]; then say "[dry-run] ${desc}"; else say "${desc}"; "$@"; fi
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
say "Subscription: ${SUB_NAME}"
say "Repository:   ${REPO}"
say "Vault:        ${VAULT}"
if [ "${YES}" != 1 ] && [ "${DRY}" != 1 ]; then
  [ -t 0 ] || die "confirmation needs a terminal: use --yes"
  read -r -p "Make these changes? Type yes to continue: " answer
  [ "${answer}" = "yes" ] || die "not confirmed"
fi

REDIRECT="https://${WEB_HOST}/.auth/login/aad/callback"
say "redirect URI: ${REDIRECT}"

USER_ID="$(az ad signed-in-user show --query id -o tsv)"
[ -n "${USER_ID}" ] || die "cannot read the signed-in user"

# ensure_sp APPID: prints the service principal id, creating it only if missing.
ensure_sp() {
  local id
  id="$(az ad sp list --filter "appId eq '$1'" --query '[0].id' -o tsv)" || return 1
  if [ -z "${id}" ]; then id="$(az ad sp create --id "$1" --query id -o tsv)" || return 1; fi; [ -n "${id}" ] || return 1
  printf '%s' "${id}"
}
GRAPH_ASSIGN() { printf 'https://graph.microsoft.com/v1.0/servicePrincipals/%s/appRoleAssignedTo' "${SP_ID}"; }
fetch_assigned() { az rest --method GET --uri "$(GRAPH_ASSIGN)" --query value -o json; }
# post_assign: assigns the signed-in user unless already assigned; safe to repeat.
post_assign() {
  local n
  n="$(fetch_assigned | jq -r --arg u "${USER_ID}" '[.[]|select(.principalId==$u)]|length')" || return 1
  [ "${n}" = 0 ] || return 0
  az rest --method POST --uri "$(GRAPH_ASSIGN)" --headers "Content-Type=application/json" \
    --body "@${TMP}/assign.json" --output none
}
sp_required() { az ad sp show --id "${SP_ID}" --query appRoleAssignmentRequired -o tsv; }

# ------------------------------------------------------ app registration
say "== App registration ${AUTH_APP}"
APP_ID="$(az ad app list --filter "displayName eq '${AUTH_APP}'" --query '[0].appId' -o tsv)"
if [ -z "${APP_ID}" ]; then
  if [ "${DRY}" = 1 ]; then
    say "[dry-run] create app registration ${AUTH_APP}"
  else
    say "create app registration ${AUTH_APP}"
    APP_ID="$(az ad app create --display-name "${AUTH_APP}" --sign-in-audience AzureADMyOrg \
      --web-redirect-uris "${REDIRECT}" --enable-id-token-issuance true --query appId -o tsv)"
  fi
else
  cur="$(az ad app show --id "${APP_ID}" -o json)"
  uris="$(jq -c '.web.redirectUris // []' <<<"${cur}")"
  if [ "${uris}" != "$(jq -nc --arg u "${REDIRECT}" '[$u]')" ] \
     || [ "$(jq -r '.web.implicitGrantSettings.enableIdTokenIssuance // false' <<<"${cur}")" != "true" ] \
     || [ "$(jq -r '.signInAudience' <<<"${cur}")" != "AzureADMyOrg" ]; then
    change "update ${AUTH_APP}: single tenant, ID tokens, redirect URI" \
      az ad app update --id "${APP_ID}" --sign-in-audience AzureADMyOrg \
        --web-redirect-uris "${REDIRECT}" --enable-id-token-issuance true
  fi
fi

SP_ID=""
[ -z "${APP_ID}" ] || SP_ID="$(retry az ad sp list --filter "appId eq '${APP_ID}'" --query '[0].id' -o tsv)"
if [ -z "${SP_ID}" ]; then
  if [ "${DRY}" = 1 ]; then
    say "[dry-run] create service principal for ${AUTH_APP}"
  else
    say "create service principal for ${AUTH_APP}"
    SP_ID="$(retry ensure_sp "${APP_ID}")"
  fi
fi
assigned="[]"
if [ -n "${SP_ID}" ]; then
  req="$(retry sp_required)"
  if [ "${req,,}" != "true" ]; then
    change "require assignment for ${AUTH_APP}" retry az ad sp update --id "${SP_ID}" --set appRoleAssignmentRequired=true
  fi
  assigned="$(retry fetch_assigned)"
else
  [ "${DRY}" = 1 ] || die "no service principal id for ${AUTH_APP}"
  say "[dry-run] require assignment for ${AUTH_APP}"
fi
if [ "$(jq -r --arg u "${USER_ID}" '[.[]|select(.principalId==$u)]|length' <<<"${assigned}")" = 0 ]; then
  jq -n --arg p "${USER_ID}" --arg r "${SP_ID}" --arg a "${APP_ROLE_DEFAULT}" \
    '{principalId:$p, resourceId:$r, appRoleId:$a}' >"${TMP}/assign.json"
  change "assign the signed-in user to ${AUTH_APP}" retry post_assign
fi
for other in $(jq -r --arg u "${USER_ID}" '.[]|select(.principalId!=$u)|.id' <<<"${assigned}"); do
  change "remove another assignment from ${AUTH_APP}" \
    retry az rest --method DELETE --uri "$(GRAPH_ASSIGN)/${other}"
done

# ------------------------------------------------------------------ vault
say "== Vault ${VAULT}"
VAULT_ID="$(az keyvault show --name "${VAULT}" --query id -o tsv 2>/dev/null || true)"
[ -n "${VAULT_ID}" ] || die "vault ${VAULT} not found: apply Terraform key-vaults first"
OFFICER="$(az role definition list --name "Key Vault Secrets Officer" --query '[0].name' -o tsv)"
[ -n "${OFFICER}" ] || die "role not found: Key Vault Secrets Officer"
have_role="$(az role assignment list --assignee-object-id "${USER_ID}" --fill-principal-name false --role "${OFFICER}" --scope "${VAULT_ID}" -o json \
  | jq -r --arg s "${VAULT_ID}" '[.[]|select((.scope|ascii_downcase)==($s|ascii_downcase))]|length')"
if [ "${have_role}" = 0 ]; then
  change "assign Key Vault Secrets Officer on ${VAULT} to the signed-in user" \
    retry az role assignment create --assignee-object-id "${USER_ID}" --assignee-principal-type User \
      --role "${OFFICER}" --scope "${VAULT_ID}" --output none
fi
# A dry run by someone without the role must not read the vault.
VAULT_READ=1
if [ "${DRY}" = 1 ] && [ "${have_role}" = 0 ]; then
  VAULT_READ=0
  say "the signed-in user does not hold the vault role yet: not reading ${VAULT}"
fi
if [ "${DRY}" != 1 ]; then
  say "waiting until the vault accepts the signed-in user"
  retry az keyvault secret list --vault-name "${VAULT}" --maxresults 1 --output none \
    || die "the signed-in user cannot use ${VAULT} yet: run again in a few minutes"
fi

# secret_absent NAME: true only for a secret that certainly does not exist.
secret_absent() {
  local out
  if out="$(az keyvault secret show --vault-name "${VAULT}" --name "$1" --query id -o tsv 2>&1)"; then
    return 1
  fi
  case "${out}" in
    *SecretNotFound*) return 0 ;;
    *) die "cannot read secret $1: ${out%%$'\n'*}" ;;
  esac
}
# store_secret NAME VALUE [EXPIRES]: the value goes through a mode 600 file, no newline.
store_secret() {
  local name="$1" value="$2" expires="${3:-}" f
  if [ "${DRY}" = 1 ]; then say "[dry-run] set vault secret ${name}"; return 0; fi
  say "set vault secret ${name}"
  f="$(mktemp "${TMP}/secret.XXXXXX")"
  chmod 600 "${f}"
  printf '%s' "${value}" >"${f}"
  if [ -n "${expires}" ]; then
    retry az keyvault secret set --vault-name "${VAULT}" --name "${name}" --file "${f}" --expires "${expires}" --output none || return 1
  else
    retry az keyvault secret set --vault-name "${VAULT}" --name "${name}" --file "${f}" --output none || return 1
  fi
  rm -f "${f}"
}

if [ "${VAULT_READ}" = 0 ]; then
  store_secret dbr-web-secret ""
  store_secret dbr-web-allowed-principal-ids ""
  say "[dry-run] create a client secret for ${AUTH_APP} (one year) and store it"
else
if secret_absent dbr-web-secret; then
  store_secret dbr-web-secret "$(openssl rand -base64 48 | tr -d '\n')"
else say "vault secret dbr-web-secret: kept"; fi
if secret_absent dbr-web-allowed-principal-ids; then
  store_secret dbr-web-allowed-principal-ids "${USER_ID}"
else say "vault secret dbr-web-allowed-principal-ids: kept"; fi
if secret_absent dbr-web-auth-client-secret || [ "${ROTATE}" = 1 ]; then
  if [ "${DRY}" = 1 ]; then
    say "[dry-run] create a client secret for ${AUTH_APP} (one year) and store it"
  else
    ends="$(date -u -d '+364 days' +%Y-%m-%dT%H:%M:%SZ)"
    say "create a client secret for ${AUTH_APP}"
    retry az ad app credential list --id "${APP_ID}" --output none \
      || die "${AUTH_APP} is not readable yet: run this script again in a few minutes"
    new_secret="$(az ad app credential reset --id "${APP_ID}" --append --display-name "dbr-web-auth" \
      --end-date "${ends}" --query password -o tsv)"
    [ -n "${new_secret}" ] || die "no client secret returned"
    if ! store_secret dbr-web-auth-client-secret "${new_secret}" "${ends}"; then
      die "a client secret named dbr-web-auth was created for ${AUTH_APP} but could not be written to ${VAULT}: run this script again, then remove the unused dbr-web-auth credential from ${AUTH_APP}"
    fi
    new_secret=""
  fi
else say "vault secret dbr-web-auth-client-secret: kept"; fi
fi

# ----------------------------------------------------------------- GitHub
say "== GitHub variables"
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
REPO_ID="$(gh api "repos/${REPO}" --jq .id)"
ENV_VARS="repositories/${REPO_ID}/environments/${ENVIRONMENT}/variables"
set_var() {
  local name="$1" value="$2" cur
  if gh_read "${ENV_VARS}/${name}"; then
    cur="$(jq -r '.value' <<<"${GH_OUT}")"
    [ "${cur}" != "${value}" ] || { say "variable ${name}: already set"; return 0; }
    change "update variable ${name}" gh api -X PATCH "${ENV_VARS}/${name}" -f name="${name}" -f value="${value}" --silent
  else
    change "create variable ${name}" gh api -X POST "${ENV_VARS}" -f name="${name}" -f value="${value}" --silent
  fi
}
set_var WEB_AUTH_CLIENT_ID "${APP_ID:-dry-run}"
if [ "${DRY}" != 1 ]; then
  for s in dbr-web-secret dbr-web-allowed-principal-ids dbr-web-auth-client-secret; do
    ! secret_absent "${s}" || die "vault secret ${s} is missing: not setting WEB_SECRETS_READY"
  done
fi
set_var WEB_SECRETS_READY true

cat <<NEXT

Web sign-in is set up. Next:
  1. Run the Terraform Key Vaults workflow (grants the web identity its secrets).
  2. Run the Terraform Web workflow.
  3. Open the web UI and accept Microsoft's one-time consent prompt as the
     directory's administrator.
NEXT
