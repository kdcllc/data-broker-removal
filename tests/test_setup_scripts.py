"""Runs the two setup scripts against stub `az` and `gh` executables. No network, no real CLI."""

# ruff: noqa: E501

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from .conftest import ROOT

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "jq", "openssl")),
    reason="the setup scripts need bash, jq and openssl",
)

AZURE = ROOT / "scripts" / "setup-azure.sh"
WEB_AUTH = ROOT / "scripts" / "setup-web-auth.sh"
SUB = "/subscriptions/aaaaaaaa-0000-0000-0000-000000000001"
ALERT = "alerts@example.test"
CLIENT_SECRET = "client-secret-value-for-tests"
WEB_SECRET_NAMES = ("dbr-web-secret", "dbr-web-allowed-principal-ids", "dbr-web-auth-client-secret")

# The stubs keep their state as files in $STUB_DIR and log every call to calls.log.
AZ_STUB = r"""#!/usr/bin/env bash
D="$STUB_DIR"
echo "az $*" >> "$D/calls.log"
a="$*"
arg_after() { local k="$1"; shift; while [ $# -gt 0 ]; do [ "$1" = "$k" ] && { echo "$2"; return; }; shift; done; }
case "$a" in
  "account show --query name"*) echo "Test Subscription" ;;
  "account show --query id"*) echo "aaaaaaaa-0000-0000-0000-000000000001" ;;
  "account show --query tenantId"*) echo "bbbbbbbb-0000-0000-0000-000000000002" ;;
  "group exists"*) echo true ;;
  "storage account show"*) case "$a" in *--query*) printf 'TLS1_2\tFalse\tFalse\n' ;; esac ;;
  "storage account blob-service-properties show"*) printf 'True\tTrue\t14\n' ;;
  "ad app list"*) cat "$D/app_id" 2>/dev/null || true ;;
  "ad app create"*) echo "cccccccc-0000-0000-0000-000000000003" | tee "$D/app_id" ;;
  "ad sp list"*) cat "$D/sp_id" 2>/dev/null || true ;;
  "ad sp create"*)
    if [ -e "$D/sp_create_fails" ]; then echo "Insufficient privileges" >&2; exit 1; fi
    echo "dddddddd-0000-0000-0000-000000000004" | tee "$D/sp_id" ;;
  "ad sp show"*) echo false ;;
  "ad app federated-credential list"*)
    if [ -e "$D/fedcred_list_fails" ]; then echo "Forbidden" >&2; exit 1; fi
    cat "$D/fedcred.json" 2>/dev/null || echo '[]' ;;
  "role definition list"*) echo "role-$(echo "$a" | sed -E 's/.*--name (.*) --query.*/\1/' | tr ' ' '_')" ;;
  "role assignment list"*) cat "$D/roles.json" 2>/dev/null || echo '[]' ;;
  "resource show"*) echo "test.eastus.azurecontainerapps.io" ;;
  "ad signed-in-user show"*) echo "eeeeeeee-0000-0000-0000-000000000005" ;;
  "keyvault show"*) echo "$SUB_ID/resourceGroups/rg-test/providers/Microsoft.KeyVault/vaults/kv-test" ;;
  "keyvault secret show"*)
    n="$(arg_after --name $a)"
    if [ -e "$D/secret_read_error" ]; then echo "Forbidden: caller lacks access" >&2; exit 1; fi
    if [ -e "$D/secrets/$n" ]; then echo "https://kv.test/secrets/$n"; exit 0; fi
    echo "(SecretNotFound) A secret with that name was not found" >&2; exit 1 ;;
  "keyvault secret set"*)
    n="$(arg_after --name $a)"; f="$(arg_after --file $a)"
    mkdir -p "$D/secrets"; cp "$f" "$D/secrets/$n"; stat -c %a "$f" > "$D/secrets/$n.mode" ;;
  "ad app show"*)
    u="$(cat "$D/redirect_uri" 2>/dev/null || echo https://dbr.moedim.dev/.auth/login/aad/callback)"
    echo '{"signInAudience":"AzureADMyOrg","web":{"redirectUris":["'"$u"'"],"implicitGrantSettings":{"enableIdTokenIssuance":true}}}' ;;
  "ad app credential reset"*) echo "$CLIENT_SECRET_VALUE" ;;
  "rest --method GET"*) echo '[]' ;;
esac
exit 0
"""

GH_STUB = r"""#!/usr/bin/env bash
D="$STUB_DIR"
echo "gh $*" >> "$D/calls.log"
case "$1 $2" in
  "auth status") exit 0 ;;
  "secret set") cat > "$D/secret_stdin_$3"; exit 0 ;;
  "secret list") exit 0 ;;
esac
[ "$1" = api ] || exit 0
shift
method=GET; path=""; name=""; value=""
while [ $# -gt 0 ]; do
  case "$1" in
    -X) method="$2"; shift 2 ;;
    --jq|--input) shift 2 ;;
    -f) case "$2" in name=*) name="${2#name=}" ;; value=*) value="${2#value=}" ;; esac; shift 2 ;;
    --silent) shift ;;
    *) path="$1"; shift ;;
  esac
done
[ "$method" = GET ] || { [ -t 0 ] || cat > /dev/null; }
notfound() { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
sane="$(echo "$path" | tr '/' '_')"
if [ -e "$D/status_$sane" ]; then echo "gh: Bad Gateway (HTTP $(cat "$D/status_$sane"))" >&2; exit 1; fi
case "$path" in
  user) echo 4242 ;;
  repos/*/actions/oidc/customization/sub) cat "$D/oidc_sub.json" ;;
  repos/*/environments/*/deployment-branch-policies)
    if [ "$method" = POST ]; then echo '{"branch_policies":[{"name":"main"}]}' > "$D/policies.json"; exit 0; fi
    cat "$D/policies.json" 2>/dev/null || notfound ;;
  repos/*/environments/*)
    if [ "$method" = PUT ]; then
      echo '{"protection_rules":[{"type":"required_reviewers","prevent_self_review":false,"reviewers":[{"reviewer":{"id":4242}}]}],"deployment_branch_policy":{"custom_branch_policies":true}}' > "$D/env.json"
      exit 0
    fi
    cat "$D/env.json" 2>/dev/null || notfound ;;
  */variables/*)
    if [ "$method" = GET ]; then cat "$D/var_${path##*/}" 2>/dev/null || notfound; exit 0; fi
    echo "{\"value\":\"$value\"}" > "$D/var_${path##*/}" ;;
  */variables)
    echo "{\"value\":\"$value\"}" > "$D/var_$name" ;;
  repos/*) echo 777 ;;
esac
exit 0
"""


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.stub = root / "stub"
        self.stub.mkdir()
        bindir = root / "bin"
        bindir.mkdir()
        for name, body in (("az", AZ_STUB), ("gh", GH_STUB)):
            (bindir / name).write_text(body)
            (bindir / name).chmod(0o755)
        (self.stub / "oidc_sub.json").write_text('{"use_default": true}')
        (self.stub / "app_id").write_text("cccccccc-0000-0000-0000-000000000003")
        (self.stub / "sp_id").write_text("dddddddd-0000-0000-0000-000000000004")
        self.env = {
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "HOME": str(root),
            "STUB_DIR": str(self.stub),
            "SUB_ID": SUB,
            "SETUP_RETRIES": "2",
            "SETUP_RETRY_SLEEP": "0",
            "ALERT_EMAIL": ALERT,
            "CLIENT_SECRET_VALUE": CLIENT_SECRET,
        }

    def run(self, script: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(script), "--yes", *args],
            env=self.env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )

    @property
    def calls(self) -> list[str]:
        log = self.stub / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def first(self, pattern: str) -> int:
        for i, line in enumerate(self.calls):
            if re.search(pattern, line):
                return i
        raise AssertionError(f"no call matches {pattern!r}")

    def count(self, pattern: str) -> int:
        return sum(1 for line in self.calls if re.search(pattern, line))

    def var(self, name: str) -> str | None:
        f = self.stub / f"var_{name}"
        return json.loads(f.read_text())["value"] if f.exists() else None


@pytest.fixture
def box(tmp_path) -> Sandbox:
    return Sandbox(tmp_path)


MUTATING = re.compile(
    r"^az (?:[\w-]+ ){0,3}(?:create|update|delete|set|reset)(?: |$)"
    r"|^az rest --method (?:POST|PUT|PATCH|DELETE)"
    r"|^gh (?:secret set|api .*(?:-X |-f ))"
)


def writes(box: Sandbox) -> list[str]:
    return [c for c in box.calls if MUTATING.search(c)]


def github_writes(box: Sandbox) -> list[str]:
    return [c for c in writes(box) if c.startswith("gh ")]


# ---------------------------------------------------------------- setup-azure


def test_azure_dry_run_changes_nothing(box):
    (box.stub / "app_id").unlink()  # nothing exists yet: the most it could create
    (box.stub / "sp_id").unlink()
    r = box.run(AZURE, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert writes(box) == []
    assert "[dry-run] create app registration" in r.stdout
    assert "[dry-run] set environment secret AZURE_CLIENT_ID" in r.stdout
    assert not list(box.stub.glob("var_*")) and not (box.stub / "env.json").exists()
    assert not list(box.stub.glob("secret_stdin_*"))


def test_azure_subject_is_the_default_form(box):
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert "federated subject: repo:kdcllc/data-broker-removal:environment:prod" in r.stdout


def test_azure_subject_uses_the_immutable_prefix(box):
    (box.stub / "oidc_sub.json").write_text(
        json.dumps(
            {
                "use_default": True,
                "use_immutable_subject": True,
                "sub_claim_prefix": "repository_owner_id:1:repository_id:2",
            }
        )
    )
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert "federated subject: repository_owner_id:1:repository_id:2:environment:prod" in r.stdout


def test_azure_refuses_a_customized_subject(box):
    (box.stub / "oidc_sub.json").write_text('{"use_default": false}')
    r = box.run(AZURE)
    assert r.returncode != 0 and "customized" in r.stderr
    assert github_writes(box) == []


def test_azure_secret_values_stay_out_of_arguments_and_output(box):
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert (box.stub / "secret_stdin_ALERT_EMAIL").read_text() == ALERT  # via stdin, no newline
    assert (
        box.stub / "secret_stdin_AZURE_CLIENT_ID"
    ).read_text() == "cccccccc-0000-0000-0000-000000000003"
    for secret in (ALERT, "bbbbbbbb-0000-0000-0000-000000000002"):  # alert address, tenant id
        assert not any(secret in c for c in box.calls), secret
        assert secret not in r.stdout and secret not in r.stderr, secret
    assert box.count(r"^gh secret set") == 4
    assert (
        len(writes(box)) > 10
    )  # the write classifier sees a real run, so dry-run's empty list means something


def test_azure_reviewer_and_branch_policy_come_before_the_first_secret(box):
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    put_env = box.first(r"^gh api -X PUT repos/.*/environments/prod ")
    policy = box.first(r"^gh api -X POST repos/.*/deployment-branch-policies ")
    first_secret = box.first(r"^gh secret set")
    assert put_env < first_secret and policy < first_secret
    assert "reviewer and branch policy verified" in r.stdout


def test_azure_unconditioned_rbac_administrator_is_replaced(box):
    existing = [{"id": "/assignments/old", "scope": SUB, "condition": None}]
    (box.stub / "roles.json").write_text(json.dumps(existing))
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.count(r"^az role assignment delete") == 1  # Contributor is already right
    delete = box.first(r"^az role assignment delete --ids /assignments/old")
    create = box.first(
        r"^az role assignment create .*Role_Based_Access_Control_Administrator.*--condition "
    )
    assert delete < create
    condition = box.calls[create]
    for role in (
        "AcrPull",
        "AcrPush",
        "Key_Vault_Secrets_User",
        "Key_Vault_Secrets_Officer",  # web UI: mail vault; job: dbr-mail-oauth only
        "Cognitive_Services_OpenAI_User",
    ):
        assert f"role-{role}" in condition, role
    assert "--condition-version 2.0" in condition


def test_azure_matching_conditioned_assignment_is_kept(box):
    # Run once to learn the condition, then present it as already assigned.
    box.run(AZURE)
    create = box.calls[
        box.first(r"^az role assignment create .*Role_Based_Access_Control_Administrator")
    ]
    condition = create.split("--condition ", 1)[1].split(" --condition-version")[0]
    (box.stub / "calls.log").unlink()
    existing = [{"id": "/a/1", "scope": SUB, "condition": condition, "conditionVersion": "2.0"}]
    (box.stub / "roles.json").write_text(json.dumps(existing))
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    # The stub returns this one assignment for every role, so only the administrator
    # role matches it; Contributor sees a foreign condition and is redone.
    assert box.count(r"^az role assignment create .*Role_Based_Access_Control_Administrator") == 0
    assert "role Role Based Access Control Administrator: already assigned" in r.stdout


def test_azure_web_secrets_ready_is_created_false_and_never_reset(box):
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.var("WEB_SECRETS_READY") == "false"
    # The mail settings are read from the mail vault at run time: no flag any more.
    assert "MAIL_SECRETS_READY" not in "\n".join(box.calls)
    assert box.var("AZURE_DEPLOY_ENABLED") == "true"
    # The web script flips it; a re-run of this script must leave it alone.
    (box.stub / "var_WEB_SECRETS_READY").write_text('{"value": "true"}')
    (box.stub / "calls.log").unlink()
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.var("WEB_SECRETS_READY") == "true"
    assert box.count("WEB_SECRETS_READY") == 1  # the read only, no write
    assert not [c for c in github_writes(box) if "WEB_SECRETS_READY" in c]


def test_azure_search_key_ready_is_created_false_and_never_reset(box):
    # The key-vaults workflow fails on a missing variable, so the script creates it; the
    # owner turns it on after adding the Tavily key secret, and a re-run leaves it.
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.var("SEARCH_KEY_READY") == "false"
    (box.stub / "var_SEARCH_KEY_READY").write_text('{"value": "true"}')
    (box.stub / "calls.log").unlink()
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.var("SEARCH_KEY_READY") == "true"
    assert not [c for c in github_writes(box) if "SEARCH_KEY_READY" in c]


def test_azure_mail_oauth_ready_is_created_false_and_never_reset(box):
    # The key-vaults workflow fails on a missing variable, so the script creates it; the
    # owner turns it on after the first Outlook.com sign-in, and a re-run leaves it.
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.var("MAIL_OAUTH_READY") == "false"
    (box.stub / "var_MAIL_OAUTH_READY").write_text('{"value": "true"}')
    (box.stub / "calls.log").unlink()
    r = box.run(AZURE)
    assert r.returncode == 0, r.stderr
    assert box.var("MAIL_OAUTH_READY") == "true"
    assert not [c for c in github_writes(box) if "MAIL_OAUTH_READY" in c]


def test_azure_failing_service_principal_create_stops_before_github(box):
    (box.stub / "sp_id").unlink()
    (box.stub / "sp_create_fails").write_text("")
    r = box.run(AZURE)
    assert r.returncode != 0
    assert box.count(r"^az ad sp create") == 2  # retried, then gave up
    assert box.count(r"^gh api") == 0
    assert "AZURE_DEPLOY_ENABLED" not in "\n".join(box.calls)
    assert "WEB_SECRETS_READY" not in "\n".join(box.calls)
    assert box.var("AZURE_DEPLOY_ENABLED") is None


def test_azure_failing_federated_credential_list_exits_non_zero(box):
    (box.stub / "fedcred_list_fails").write_text("")
    r = box.run(AZURE)
    assert r.returncode != 0
    assert box.count(r"^az ad app federated-credential list") == 2
    assert box.count(r"^az ad app federated-credential (create|update)") == 0
    assert "AZURE_DEPLOY_ENABLED" not in "\n".join(box.calls)
    assert box.var("AZURE_DEPLOY_ENABLED") is None and box.var("WEB_SECRETS_READY") is None


def test_azure_github_502_on_the_environment_read_writes_nothing(box):
    (box.stub / "status_repos_kdcllc_data-broker-removal_environments_prod").write_text("502")
    r = box.run(AZURE)
    assert r.returncode != 0
    assert "HTTP 502" in r.stderr
    assert github_writes(box) == []
    assert not list(box.stub.glob("var_*")) and not list(box.stub.glob("secret_stdin_*"))


# ------------------------------------------------------------ setup-web-auth


def test_web_auth_dry_run_changes_nothing(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    r = box.run(WEB_AUTH, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert writes(box) == []
    assert "[dry-run] set vault secret dbr-web-secret" in r.stdout
    assert not list(box.stub.glob("var_*")) and not (box.stub / "secrets").exists()


def test_web_auth_secret_files_have_no_newline_and_values_stay_out_of_view(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    r = box.run(WEB_AUTH)
    assert r.returncode == 0, r.stderr
    for name in WEB_SECRET_NAMES:
        value = (box.stub / "secrets" / name).read_text()
        assert value and not value.endswith("\n"), name
        assert (box.stub / "secrets" / f"{name}.mode").read_text().strip() == "600", name
        if name != "dbr-web-allowed-principal-ids":  # the owner's id is not a secret
            assert not any(value in c for c in box.calls), name
            assert value not in r.stdout and value not in r.stderr, name
    assert (box.stub / "secrets" / "dbr-web-auth-client-secret").read_text() == CLIENT_SECRET
    assert (box.stub / "secrets" / "dbr-web-allowed-principal-ids").read_text() == (
        "eeeeeeee-0000-0000-0000-000000000005"
    )


def test_web_auth_sets_the_ready_flag_only_after_the_three_vault_secrets(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    r = box.run(WEB_AUTH)
    assert r.returncode == 0, r.stderr
    sets = [box.first(rf"^az keyvault secret set .*--name {n} ") for n in WEB_SECRET_NAMES]
    ready = box.first(r"^gh api -X POST .*-f name=WEB_SECRETS_READY -f value=true")
    assert max(sets) < ready
    assert box.var("WEB_SECRETS_READY") == "true"
    assert box.var("WEB_AUTH_CLIENT_ID") == "cccccccc-0000-0000-0000-000000000003"


def test_web_auth_rerun_keeps_existing_secrets_and_the_flag(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    assert box.run(WEB_AUTH).returncode == 0
    before = {n: (box.stub / "secrets" / n).read_text() for n in WEB_SECRET_NAMES}
    (box.stub / "calls.log").unlink()
    # The app now exists with the right settings, as Entra reports it.
    r = box.run(WEB_AUTH)
    assert r.returncode == 0, r.stderr
    assert box.count(r"^az keyvault secret set") == 0
    assert box.count(r"^az ad app credential reset") == 0
    assert "vault secret dbr-web-secret: kept" in r.stdout
    assert {n: (box.stub / "secrets" / n).read_text() for n in WEB_SECRET_NAMES} == before
    assert box.var("WEB_SECRETS_READY") == "true"


def test_web_auth_unreadable_secret_never_sets_the_ready_flag(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    (box.stub / "secret_read_error").write_text("")
    r = box.run(WEB_AUTH)
    assert r.returncode != 0
    assert "cannot read secret" in r.stderr
    assert box.count(r"^az keyvault secret set") == 0
    assert box.var("WEB_SECRETS_READY") is None


NEW_URI = "https://dbr.moedim.dev/.auth/login/aad/callback"
OLD_URI = (
    "https://ca-kdcllc-dbr-web-prod.test.eastus.azurecontainerapps.io/.auth/login/aad/callback"
)


def redirect_args(box: Sandbox, verb: str) -> list[str]:
    calls = [c for c in box.calls if c.startswith(f"az ad app {verb} ")]
    assert len(calls) == 1, calls
    values = re.findall(r"--web-redirect-uris (.*?)(?= --|$)", calls[0])
    return [uri for value in values for uri in value.split()]


def test_web_auth_new_registration_gets_exactly_the_new_redirect_uri(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    r = box.run(WEB_AUTH)
    assert r.returncode == 0, r.stderr
    assert redirect_args(box, "create") == [NEW_URI]
    assert f"redirect URI: {NEW_URI}" in r.stdout
    assert OLD_URI not in "\n".join(box.calls)


def test_web_auth_registration_with_the_old_address_is_updated_to_the_new_one_alone(box):
    (box.stub / "redirect_uri").write_text(OLD_URI)
    r = box.run(WEB_AUTH)
    assert r.returncode == 0, r.stderr
    assert redirect_args(box, "update") == [NEW_URI]
    assert box.count(r"^az ad app create") == 0


def test_web_auth_registration_with_the_new_address_is_left_alone(box):
    r = box.run(WEB_AUTH)
    assert r.returncode == 0, r.stderr
    assert box.count(r"^az ad app (create|update)") == 0


def test_web_auth_web_host_overrides_the_default(box):
    (box.stub / "app_id").unlink()
    (box.stub / "sp_id").unlink()
    r = box.run(WEB_AUTH, "--web-host", "other.example.test")
    assert r.returncode == 0, r.stderr
    assert redirect_args(box, "create") == ["https://other.example.test/.auth/login/aad/callback"]
    assert "dbr.moedim.dev" not in "\n".join(box.calls)


def test_web_auth_dry_run_without_the_vault_role_reads_no_secret_and_changes_nothing(box):
    # No role assignment is listed, so the signed-in user lacks the vault role.
    (box.stub / "secret_read_error").write_text("")  # a read would fail the run
    r = box.run(WEB_AUTH, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "does not hold the vault role yet: not reading" in r.stdout
    assert box.count(r"^az keyvault secret") == 0
    assert writes(box) == []
    assert not list(box.stub.glob("var_*")) and not (box.stub / "secrets").exists()
