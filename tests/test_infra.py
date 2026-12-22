"""Guards on the Azure infrastructure. The repo is public and sending stays off."""

import re
from pathlib import Path

import pytest
import yaml

from .conftest import ROOT

STACKS = sorted(p for p in (ROOT / "resources").iterdir() if p.is_dir())
MODULES = sorted(p for p in (ROOT / "modules").iterdir() if p.is_dir())
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def test_nine_domain_stacks():
    assert [p.name for p in STACKS] == [
        "container-apps",
        "container-registry",
        "identity",
        "key-vaults",
        "monitoring",
        "observability",
        "openai",
        "storage",
        "web",
    ]


@pytest.mark.parametrize("stack", STACKS, ids=lambda p: p.name)
def test_stack_layout(stack):
    for f in ("main.tf", "variables.tf", "providers.tf", "backend.tf", "stack-decision.md"):
        assert (stack / f).is_file(), f
    assert (stack / "envs" / "prod.tfvars").is_file()
    assert not (stack / "provider.tf").exists()
    assert "terraform_remote_state" not in "".join(p.read_text() for p in stack.glob("*.tf"))
    assert f"tfstate.dbr.{stack.name}.prod" in (stack / "stack-decision.md").read_text()


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_module_layout(module):
    assert (module / "providers.tf").is_file()
    assert not (module / "backend.tf").exists()
    assert not (module / "provider.tf").exists()


def test_no_azure_ids_in_infrastructure_or_workflows():
    files = [*(ROOT / "resources").rglob("*"), *(ROOT / "modules").rglob("*")]
    files += list((ROOT / ".github" / "workflows").glob("*"))
    for f in files:
        if f.is_file():
            assert not UUID.search(f.read_text()), f


def test_job_keeps_sending_off():
    main = (ROOT / "resources" / "container-apps" / "main.tf").read_text()
    assert re.search(r'DBR_SENDING_ENABLED\s*=\s*"false"', main)
    assert "DBR_SENDING_ENABLED=false" in (ROOT / "Dockerfile").read_text()


def test_the_main_job_checks_every_15_minutes_and_the_inbox_job_stays_manual():
    tfvars = _code(ROOT / "resources" / "container-apps" / "envs" / "prod.tfvars")
    assert re.search(r'job_args\s*=\s*\["scheduled"\]', tfvars)
    # Every 15 minutes; `dbr scheduled` honours the Run page's requests and decides from
    # the owner's schedule whether anything else runs.
    assert re.search(r'(?m)^cron_expression\s*=\s*"\*/15 \* \* \* \*"', tfvars)
    # The check reads the inbox; the inbox job is started only by hand.
    assert re.search(r"inbox_cron_expression\s*=\s*null", tfvars)
    variables = (ROOT / "resources" / "container-apps" / "variables.tf").read_text()
    assert re.search(r'variable "job_args".*?default\s*=\s*\["check"\]', variables, re.S)


def test_a_scheduled_cycle_visits_no_broker_site():
    # A cycle composes direct letters from files only: no bundled search flows exist.
    assert not (ROOT / "src" / "dbr" / "catalog" / "search_flows.yaml").exists()
    deploy = (ROOT / "docs" / "DEPLOY.md").read_text()
    assert "visits no broker site" in deploy


def test_image_holds_no_personal_data():
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    assert ignore[1] == "*"  # deny everything, then allow code only
    allowed = {line[1:] for line in ignore if line.startswith("!")}
    assert allowed == {"pyproject.toml", "uv.lock", "README.md", "LICENSE", "src/"}


def test_pull_requests_never_apply():
    workflows = sorted((ROOT / ".github" / "workflows").glob("terraform-*.yaml"))
    assert len(workflows) == 9
    for wf in workflows:
        text = wf.read_text()
        triggers = yaml.safe_load(text)[True]  # YAML reads the key `on` as True
        assert set(triggers) == {"workflow_dispatch"}, wf.name
        assert "terraform_action: ${{ inputs.terraform_action || 'plan' }}" in text, wf.name


def _block(text: str, header: str) -> str:
    """The body of a top-level HCL block, by its header line."""
    start = text.index(header)
    depth = 0
    for i, ch in enumerate(text[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise AssertionError(header)


def test_every_sending_setting_in_infrastructure_is_false():
    for f in (ROOT / "resources").rglob("*.tf"):
        for value in re.findall(r"DBR_SENDING_ENABLED\s*=\s*(\S+)", f.read_text()):
            assert value == '"false"', f


WEB = ROOT / "resources" / "web"
WEB_SECRETS = ("dbr-web-secret", "dbr-web-allowed-principal-ids", "dbr-web-auth-client-secret")


def _tf(stack: Path) -> str:
    return "".join(p.read_text() for p in sorted(stack.glob("*.tf")))


def test_the_job_stack_holds_no_web_resources():
    stack = ROOT / "resources" / "container-apps"
    text = _tf(stack).lower()
    assert "web" not in text and "azapi" not in text and "container_app_auth" not in text
    assert "web" not in (stack / "envs" / "prod.tfvars").read_text().lower()
    decision = (stack / "stack-decision.md").read_text()
    assert "container_app_auth" not in decision and "azapi" not in decision.lower()
    flow = (ROOT / ".github" / "workflows" / "terraform-container-apps.yaml").read_text()
    assert "WEB_AUTH_CLIENT_ID" not in flow
    assert "environment_tf_vars" not in flow  # the mail flag is gone; nothing else is passed


def test_web_stack_runs_the_ui_owner_only_scale_to_zero_and_sends_nothing():
    main = (WEB / "main.tf").read_text()
    web = _block(main, 'module "web_app"')
    assert '"../../modules/container_app"' in web
    assert re.search(r'args\s*=\s*\["web", "--host", "0\.0\.0\.0"\]', web)
    assert re.search(r'DBR_SENDING_ENABLED\s*=\s*"false"', web)
    assert re.search(r'DBR_WEB_AUTH\s*=\s*"entra"', web)
    assert re.search(r"min_replicas\s*=\s*0\b", web)
    assert re.search(r"max_replicas\s*=\s*1\b", web)
    assert re.search(r"target_port\s*=\s*8000\b", web)
    assert "external_enabled" not in web  # the module creates it internal
    assert "data.azurerm_user_assigned_identity.web.id" in web  # its own identity
    assert "data.azurerm_container_app_environment.this.id" in web
    assert "data.azurerm_container_app_environment_storage.data.name" in web
    assert "DBR_WEB_SECRET" in web and "DBR_WEB_ALLOWED_PRINCIPAL_IDS" in web
    assert "vault_uri}secrets/" in web  # Key Vault references, never values
    # The Mailbox page saves to the mail vault with the app's own identity.
    assert re.search(r"DBR_MAIL_VAULT_URI\s*=\s*data\.azurerm_key_vault\.mail\.vault_uri", web)
    assert re.search(
        r"AZURE_CLIENT_ID\s*=\s*data\.azurerm_user_assigned_identity\.web\.client_id", web
    )
    auth = _block(main, 'module "web_auth"')
    assert "module.web_app.id" in auth and "var.web_auth_client_id" in auth
    data = (WEB / "data.tf").read_text()
    assert "terraform_remote_state" not in _tf(WEB)
    for block in (
        'data "azurerm_user_assigned_identity" "web"',
        'data "azurerm_container_app_environment" "this"',
        'data "azurerm_container_app_environment_storage" "data"',
        'data "azurerm_container_registry" "this"',
        'data "azurerm_key_vault" "this"',
        'data "azurerm_key_vault" "mail"',
    ):
        assert block in data, block
    assert '"kv-${var.organization_name}-${var.resource}-mail-${var.environment}"' in data
    assert 'name                = "id-${var.organization_name}-${var.resource}-web-' in data
    assert 'data "azurerm_storage_account"' not in data  # no account key in this state
    assert "tfstate.dbr.web.prod" in (WEB / "stack-decision.md").read_text()


def test_web_app_module_starts_internal_and_https_only():
    module = (ROOT / "modules" / "container_app" / "main.tf").read_text()
    ingress = _block(module, "ingress {")
    assert re.search(r"external_enabled\s*=\s*false\b", ingress)
    assert re.search(r"allow_insecure_connections\s*=\s*false\b", ingress)
    lifecycle = _block(module, "lifecycle {")
    assert re.search(r"ignore_changes\s*=\s*\[ingress\[0\]\.external_enabled\b", lifecycle)
    variables = (ROOT / "modules" / "container_app" / "variables.tf").read_text()
    assert 'variable "external_enabled"' not in variables
    assert re.search(r'variable "min_replicas".*?default\s*=\s*0\b', variables, re.S)
    assert "key_vault_secret_id" in module and re.search(r"\bvalue\s*=\s*secret", module) is None


def test_ingress_turns_external_only_after_sign_in_and_back_before_it_goes():
    main = (ROOT / "modules" / "container_app_auth" / "main.tf").read_text()
    auth = _block(main, 'resource "azapi_resource" "this"')
    assert "Microsoft.App/containerApps/authConfigs@" in auth
    assert "azapi_update_resource" not in main  # never reads and rewrites the whole app
    switch = _block(main, 'resource "azapi_resource_action" "external_ingress"')
    assert '"Microsoft.App/containerApps@2024-03-01"' in switch
    assert "resource_id = var.container_app_id" in switch
    assert re.search(r'method\s*=\s*"PATCH"', switch)
    assert re.search(r'when\s*=\s*"apply"', switch)
    assert re.search(r"external\s*=\s*true", switch)
    assert re.search(r"depends_on\s*=\s*\[azapi_resource\.this\]", switch)
    close = _block(main, 'resource "azapi_resource_action" "internal_before_sign_in_goes"')
    assert re.search(r'when\s*=\s*"destroy"', close)
    assert re.search(r'method\s*=\s*"PATCH"', close)
    assert re.search(r"external\s*=\s*false", close)
    assert re.search(r"depends_on\s*=\s*\[azapi_resource\.this\]", close)
    assert main.index('resource "azapi_resource" "this"') < main.index(
        'resource "azapi_resource_action" "external_ingress"'
    )
    for doc in (ROOT / "docs" / "DEPLOY.md", WEB / "stack-decision.md"):
        assert "azapi_update_resource" not in doc.read_text(), doc.name


def test_web_sign_in_never_allows_anonymous_access():
    auth = ROOT / "modules" / "container_app_auth"
    main = (auth / "main.tf").read_text()
    assert re.search(r"enabled\s*=\s*true", _block(main, "platform = {"))
    assert re.search(r"requireHttps\s*=\s*true", main)
    assert "excludedPaths" not in main and "AllowAnonymous" not in main
    variables = (auth / "variables.tf").read_text()
    assert '["RedirectToLoginPage", "Return401"]' in variables
    for providers in (auth / "providers.tf", WEB / "providers.tf"):
        text = providers.read_text()
        assert re.search(r'source\s*=\s*"Azure/azapi"', text)
        assert re.search(r'version\s*=\s*">= 2\.0\.0, < 3\.0\.0"', text)


def test_web_ids_are_variables_with_no_default_passed_only_to_the_web_stack():
    variables = (WEB / "variables.tf").read_text()
    client = _block(variables, 'variable "web_auth_client_id"')
    assert not re.search(r"^\s*default\s*=", client, re.M)
    assert "web_auth_client_id" not in (WEB / "envs" / "prod.tfvars").read_text()
    base = (ROOT / ".github" / "workflows" / "tf-deploy-base.yaml").read_text()
    assert "WEB_AUTH_CLIENT_ID" not in base and "web_auth_client_id" not in base
    assert "environment_tf_vars:" in base
    flows = (ROOT / ".github" / "workflows").glob("terraform-*.yaml")
    users = [f.name for f in flows if "WEB_AUTH_CLIENT_ID" in f.read_text()]
    assert users == ["terraform-web.yaml"]


def test_web_workflow_follows_the_per_domain_pattern():
    flow = (ROOT / ".github" / "workflows" / "terraform-web.yaml").read_text()
    assert "uses: ./.github/workflows/tf-deploy-base.yaml" in flow
    assert "working_directory: resources/web" in flow
    assert "backend_state_key: tfstate.dbr.web.${{ inputs.environment || 'prod' }}" in flow
    assert "environment_tf_vars: web_auth_client_id=WEB_AUTH_CLIENT_ID" in flow
    assert "confirm_destroy: ${{ inputs.confirm_destroy || false }}" in flow


def test_web_identity_has_only_pull_and_its_three_secrets():
    identity = (ROOT / "resources" / "identity" / "main.tf").read_text()
    web_id = _block(identity, 'module "web_identity"')
    assert re.search(r'name_segment\s*=\s*"web"', web_id)
    module = (ROOT / "modules" / "user_assigned_identity" / "main.tf").read_text()
    assert "var.name_segment" in module
    registry = (ROOT / "resources" / "container-registry" / "main.tf").read_text()
    pull = _block(registry, 'module "web_pulls_images"')
    assert '"AcrPull"' in pull and "data.azurerm_user_assigned_identity.web" in pull
    assert "module.container_registry.id" in pull
    vault = (ROOT / "resources" / "key-vaults" / "main.tf").read_text()
    secrets = _block(vault, 'module "web_reads_its_secrets"')
    assert '"../../modules/role_assignments"' in secrets
    assert '"Key Vault Secrets User"' in secrets
    assert 'name => "${module.key_vault.id}/secrets/${name}"' in secrets
    assert "data.azurerm_user_assigned_identity.web" in secrets
    assert re.search(
        r"for name in var\.web_secret_names :.*\n\s*if var\.web_secrets_ready", secrets
    )
    assert "for_each" in (ROOT / "modules" / "role_assignments" / "main.tf").read_text()
    # Neither identity holds a role on the main vault as a whole: the web identity only
    # its own three secrets, the job's only the one search-key secret (the main vault
    # holds the web UI's secrets). Both get one role on the mail vault (see the mail
    # vault test).
    roles = re.findall(r'module "(\w+)"', _code(ROOT / "resources" / "key-vaults" / "main.tf"))
    assert roles == [
        "key_vault",
        "job_reads_secrets",  # empty placeholder until the old grant is deleted
        "web_reads_its_secrets",
        "job_reads_search_key",
        "mail_key_vault",
        "web_writes_mail_secrets",
        "job_reads_mail_secrets",
        "job_writes_mail_oauth",
    ]
    assert "mail" not in _block(vault, 'module "web_reads_its_secrets"')
    # Both stacks name the same three secrets.
    for stack in ("key-vaults", "web"):
        text = (ROOT / "resources" / stack / "variables.tf").read_text()
        for name in WEB_SECRETS:
            assert f'"{name}"' in text, (stack, name)


def test_image_includes_the_web_extra():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert dockerfile.count("--extra web") == 2
    assert "EXPOSE 8000" in dockerfile


def test_environment_tf_vars_loop_does_not_glob():
    base = (ROOT / ".github" / "workflows" / "tf-deploy-base.yaml").read_text()
    loop = base.index("for pair in ${ENVIRONMENT_TF_VARS}")
    off = base.rfind("set -f", 0, loop)
    assert off != -1 and "done" not in base[off:loop]
    done = base.index("done", loop)
    assert "set +f" in base[done : done + 40]


def test_deploy_doc_applies_identity_first_and_locks_out_with_a_placeholder():
    doc = (ROOT / "docs" / "DEPLOY.md").read_text()
    assert "set it to an empty value" not in doc
    assert "`none`" in doc
    assert re.search(r"existing deployment.{0,200}Terraform Identity", doc, re.S)


WORKFLOWS = ROOT / ".github" / "workflows"
MONITORING = ROOT / "resources" / "monitoring"
CONTAINER_APPS = ROOT / "resources" / "container-apps"


def _code(path: Path) -> str:
    """File text without comment lines."""
    return "\n".join(
        line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")
    )


def test_no_workflow_uploads_artifacts():
    flows = [*WORKFLOWS.glob("*.yaml"), *WORKFLOWS.glob("*.yml")]
    assert len(flows) >= 12
    for wf in flows:
        assert "upload-artifact" not in wf.read_text(), wf.name


def test_every_stack_has_a_workflow_and_the_reverse():
    flows = {p.name for p in WORKFLOWS.glob("terraform-*.yaml")}
    assert flows == {f"terraform-{p.name}.yaml" for p in STACKS}
    for stack in STACKS:
        text = (WORKFLOWS / f"terraform-{stack.name}.yaml").read_text()
        assert f"working_directory: resources/{stack.name}\n" in text, stack.name
        assert f"backend_state_key: tfstate.dbr.{stack.name}." in text, stack.name


def test_alert_email_is_off_by_default_and_only_monitoring_passes_it():
    base = yaml.safe_load((WORKFLOWS / "tf-deploy-base.yaml").read_text())
    option = base[True]["workflow_call"]["inputs"]["alert_email"]
    assert option["default"] is False and option["type"] == "boolean"
    users = []
    for wf in sorted(WORKFLOWS.glob("terraform-*.yaml")):
        job = yaml.safe_load(wf.read_text())["jobs"]["terraform"]
        if "alert_email" in job["with"]:
            assert job["with"]["alert_email"] is True, wf.name
            users.append(wf.name)
    assert users == ["terraform-monitoring.yaml"]


def test_alert_email_variable_is_sensitive_with_no_default():
    block = _block((MONITORING / "variables.tf").read_text(), 'variable "alert_email"')
    assert re.search(r"sensitive\s*=\s*true", block)
    assert not re.search(r"^\s*default\s*=", block, re.M)
    assert "alert_email" not in _code(MONITORING / "envs" / "prod.tfvars")


def test_openai_account_has_no_keys_and_one_role_for_the_job_identity_only():
    account = (ROOT / "modules" / "cognitive_account" / "main.tf").read_text()
    assert re.search(r"local_auth_enabled\s*=\s*false\b", account)
    main = (ROOT / "resources" / "openai" / "main.tf").read_text()
    assert main.count("modules/role_assignment") == 1
    role = _block(main, 'module "job_calls_model"')
    assert '"Cognitive Services OpenAI User"' in role
    assert re.search(r"scope\s*=\s*module\.cognitive_account\.id\b", role)
    assert "data.azurerm_user_assigned_identity.this.principal_id" in role
    data = (ROOT / "resources" / "openai" / "data.tf").read_text()
    assert (
        'name                = "id-${var.organization_name}-${var.resource}-${var.environment}"'
        in data
    )
    granting = [
        f.relative_to(ROOT).as_posix()
        for f in (ROOT / "resources").rglob("*.tf")
        if "Cognitive Services OpenAI" in f.read_text()
    ]
    assert granting == ["resources/openai/main.tf"]


def test_environment_logs_to_log_analytics_and_the_job_module_has_no_provider_block():
    env = (ROOT / "modules" / "container_app_environment" / "main.tf").read_text()
    assert re.search(r'logs_destination\s*=\s*"log-analytics"', env)
    for f in (ROOT / "modules" / "container_app_job").glob("*.tf"):
        assert not re.search(r'^\s*provider\s+"', _code(f), re.M), f.name  # count needs none


def test_budget_is_25_dollars_notifying_at_80_and_100_percent():
    variables = (MONITORING / "variables.tf").read_text()
    amount = _block(variables, 'variable "budget_amount"')
    assert re.search(r"default\s*=\s*25\b", amount)
    thresholds = _block(
        (ROOT / "modules" / "consumption_budget" / "variables.tf").read_text(),
        'variable "thresholds"',
    )
    assert re.search(r"default\s*=\s*\[80,\s*100\]", thresholds)
    budget = _block((MONITORING / "main.tf").read_text(), 'module "budget"')
    assert "amount               = var.budget_amount" in budget
    assert "thresholds" not in budget  # the module default is what runs
    assert "budget_amount" not in _code(MONITORING / "envs" / "prod.tfvars")


def test_secret_ready_flags_default_false_and_are_never_in_tfvars():
    variables = (ROOT / "resources" / "key-vaults" / "variables.tf").read_text()
    for flag in ("web_secrets_ready", "mail_oauth_ready"):
        block = _block(variables, f'variable "{flag}"')
        assert re.search(r"type\s*=\s*bool", block), flag
        assert re.search(r"default\s*=\s*false\b", block), flag
    for tfvars in (ROOT / "resources").rglob("*.tfvars"):
        text = _code(tfvars)
        assert "secrets_ready" not in text, tfvars


def test_the_mail_gate_is_gone_everywhere():
    files = [
        *(ROOT / "resources").rglob("*.tf"),
        *(ROOT / "resources").rglob("*.tfvars"),
        *(ROOT / "resources").rglob("*.md"),
        *WORKFLOWS.glob("*.yaml"),
        *(ROOT / "scripts").glob("*.sh"),
        ROOT / "docs" / "DEPLOY.md",
        ROOT / "docs" / "PLAN.md",
        ROOT / "README.md",
    ]
    for f in files:
        for line in f.read_text().splitlines():
            if "MAIL_SECRETS_READY" in line or "mail_secrets_ready" in line:
                # Only the upgrade note may name the old variable, to say it is unused.
                assert f.name == "DEPLOY.md" and "no longer read" in line, (f, line)


def test_both_jobs_always_exist_and_read_the_mail_vault_at_run_time():
    main = (CONTAINER_APPS / "main.tf").read_text()
    inbox = _block(main, 'module "inbox_job"')
    assert "count" not in inbox and "for_each" not in inbox
    assert re.search(r'args\s*=\s*\["inbox"\]', inbox)
    cycle = _block(main, 'module "cycle_job"')
    for job in (inbox, cycle):
        # No Container Apps secret for mail: the code reads the vault with the identity.
        assert "key_vault_secrets" not in job and "secret_env" not in job
        assert re.search(r"env\s*=\s*local\.job_env\b", job)
        assert "data.azurerm_user_assigned_identity.this.id" in job
    env = _block(main, "job_env = {")
    assert re.search(r"DBR_MAIL_VAULT_URI\s*=\s*data\.azurerm_key_vault\.mail\.vault_uri", env)
    # The jobs get the main vault's address only to read the one search-key secret.
    assert re.search(r"DBR_APP_VAULT_URI\s*=\s*data\.azurerm_key_vault\.app\.vault_uri", env)
    assert "DBR_KEY_VAULT_URI" not in env
    # Search is on in Azure (the owner raised it in PR #24); sending stays off.
    assert re.search(r'DBR_SEARCH_ENABLED\s*=\s*"true"', env)
    assert "AZURE_CLIENT_ID" in env
    moved = _block(main, "moved {")
    assert "from = module.inbox_job[0]" in moved and "to   = module.inbox_job" in moved
    data = (CONTAINER_APPS / "data.tf").read_text()
    assert 'data "azurerm_key_vault" "mail"' in data
    assert '"kv-${var.organization_name}-${var.resource}-mail-${var.environment}"' in data
    outputs = (CONTAINER_APPS / "outputs.tf").read_text()
    assert "module.inbox_job.name" in outputs


def test_the_mail_vault_is_rbac_only_with_purge_protection_and_two_roles():
    module = (ROOT / "modules" / "key_vault" / "main.tf").read_text()
    assert re.search(r"rbac_authorization_enabled\s*=\s*true", module)
    assert re.search(r"purge_protection_enabled\s*=\s*true", module)
    assert "var.name_segment" in module
    assert re.search(r"length\(local\.name\) <= 24", module)
    # kv-kdcllc-dbr-mail-prod fits Key Vault's 24 characters.
    assert len("kv-kdcllc-dbr-mail-prod") <= 24
    vault = (ROOT / "resources" / "key-vaults" / "main.tf").read_text()
    mail = _block(vault, 'module "mail_key_vault"')
    assert '"../../modules/key_vault"' in mail and re.search(r'name_segment\s*=\s*"mail"', mail)
    web = _block(vault, 'module "web_writes_mail_secrets"')
    assert '"Key Vault Secrets Officer"' in web
    assert re.search(r"scope\s*=\s*module\.mail_key_vault\.id\b", web)
    assert "data.azurerm_user_assigned_identity.web.principal_id" in web
    # The job reads the mail vault with Secrets User, as deployed (same address, so the
    # assignment is kept: no rename, no moved block needed).
    job = _block(vault, 'module "job_reads_mail_secrets"')
    assert '"Key Vault Secrets User"' in job
    assert re.search(r"scope\s*=\s*module\.mail_key_vault\.id\b", job)
    assert "data.azurerm_user_assigned_identity.this.principal_id" in job
    assert "moved" not in _code(ROOT / "resources" / "key-vaults" / "main.tf")
    # It writes back a refreshed Outlook.com refresh token (dbr.mail.oauth) with Secrets
    # Officer on the one secret dbr-mail-oauth, never the vault, and only once the
    # owner's flag says the secret exists (a role assignment needs its scope).
    oauth = _block(vault, 'module "job_writes_mail_oauth"')
    assert '"../../modules/role_assignments"' in oauth
    assert '"Key Vault Secrets Officer"' in oauth
    assert "data.azurerm_user_assigned_identity.this.principal_id" in oauth
    assert 'oauth = "${module.mail_key_vault.id}/secrets/dbr-mail-oauth"' in oauth
    assert re.search(r"key => scope if var\.mail_oauth_ready\s*\n", oauth)
    assert "module.mail_key_vault.id\n" not in oauth and "scope    " not in oauth
    # Secrets Officer is granted twice: to the web identity on the mail vault, and to the
    # job identity on dbr-mail-oauth only. Nowhere else.
    officer = [
        f.relative_to(ROOT).as_posix()
        for f in (ROOT / "resources").rglob("*.tf")
        if "Secrets Officer" in _code(f)
    ]
    assert officer == ["resources/key-vaults/main.tf"]
    code = _code(ROOT / "resources" / "key-vaults" / "main.tf")
    assert code.count("Secrets Officer") == 2
    for name in re.findall(r'module "(\w+)"', vault):
        if "Secrets Officer" in _block(vault, f'module "{name}"'):
            assert name in {"web_writes_mail_secrets", "job_writes_mail_oauth"}, name
    assert re.search(
        r"scope\s*=\s*module\.mail_key_vault\.id\b",
        _block(vault, 'module "web_writes_mail_secrets"'),
    )


def test_terraform_never_holds_a_secret_value():
    for f in [*(ROOT / "resources").rglob("*.tf"), *(ROOT / "modules").rglob("*.tf")]:
        text = f.read_text()
        assert "azurerm_key_vault_secret" not in text, f
        for name in (
            "dbr-mail-smtp",
            "dbr-mail-imap",
            "dbr-mail-oauth",
            "password",
            "authserv",
            "refresh_token",
        ):
            assert f'"{name}' not in text, f


def test_mail_secret_names_are_the_documented_ones():
    from dbr.mail.vault import ALL_SECRETS, MAIL_SECRETS

    documented = {"dbr-mail-smtp", "dbr-mail-imap"}
    assert set(MAIL_SECRETS) == documented
    assert ALL_SECRETS == ("dbr-mail-oauth", "dbr-mail-imap", "dbr-mail-smtp")
    deploy = (ROOT / "docs" / "DEPLOY.md").read_text()
    for name in documented:
        assert f"`{name}`" in deploy, name
    for old in ("dbr-smtp-password", "dbr-imap-password", "dbr-imap-authserv-id"):
        assert old not in deploy, old


def test_workflows_pass_the_ready_flags_from_github_variables():
    flow = (WORKFLOWS / "terraform-key-vaults.yaml").read_text()
    assert (
        "environment_tf_vars: web_secrets_ready=WEB_SECRETS_READY "
        "mail_oauth_ready=MAIL_OAUTH_READY search_key_ready=SEARCH_KEY_READY\n" in flow
    )
    users = [f.name for f in WORKFLOWS.glob("terraform-*.yaml") if "_READY" in f.read_text()]
    assert users == ["terraform-key-vaults.yaml"]


def test_terraform_leaves_the_running_image_to_the_image_workflow():
    app = _code(ROOT / "modules" / "container_app" / "main.tf")
    job = _code(ROOT / "modules" / "container_app_job" / "main.tf")
    for text in (app, job):
        line = next(x for x in text.splitlines() if "ignore_changes" in x)
        assert "template[0].container[0].image" in line
    # The app keeps its ingress rule too.
    assert "ingress[0].external_enabled" in app


def test_image_workflow_moves_every_app_and_job_to_the_commit_image():
    flow = (WORKFLOWS / "image.yaml").read_text()
    push = flow.index('docker push "${SERVER}/dbr:${GITHUB_SHA}"')
    roll = flow.index("Roll the apps to this image")
    assert roll > push
    body = flow[roll:]
    assert 'IMAGE="${ACR_NAME}.azurecr.io/dbr:${GITHUB_SHA}"' in body
    assert 'roll job "caj-${ORG}-${WORKLOAD}-${ENVIRONMENT}"' in body
    assert 'roll job "caj-${ORG}-${WORKLOAD}-inbox-${ENVIRONMENT}"' in body
    assert 'roll app "ca-${ORG}-${WORKLOAD}-web-${ENVIRONMENT}"' in body
    # Still the only place that needs the prod environment and its approval.
    assert "environment: prod" in flow


def test_image_runs_one_at_a_time_and_never_cancel_a_waiting_run():
    flow = yaml.safe_load((WORKFLOWS / "image.yaml").read_text())
    assert flow["concurrency"] == {"group": "image-prod", "cancel-in-progress": False}
    checkout = flow["jobs"]["push"]["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0  # the roll step compares commits


# --- the roll step, run for real against a fake az ----------------------------------

FAKE_AZ = r"""#!/usr/bin/env bash
# Stands in for az. State: one file per app or job in $FAKE_AZ_STATE, holding the
# image it runs, or "missing", "missing-group" or "denied".
set -u
case "$*" in
  "extension add"*) exit 0 ;;
esac
name=""; image=""; prev=""
for arg in "$@"; do
  [ "$prev" = --name ] && name="$arg"
  [ "$prev" = --image ] && image="$arg"
  prev="$arg"
done
state="$(cat "$FAKE_AZ_STATE/$name" 2>/dev/null || echo missing)"
case "$*" in
  *" show "*)
    case "$state" in
      missing) echo "ERROR: (ResourceNotFound) The Resource '$name' was not found." >&2; exit 3 ;;
      missing-group)
        echo "ERROR: (ResourceGroupNotFound) Resource group 'rg' could not be found." >&2
        exit 3 ;;
      denied)
        echo "ERROR: (AuthorizationFailed) The client 'c0ffee' has no access" \
          "over scope '/subscriptions/0000-sub'." >&2
        exit 1 ;;
      throttled) echo "ERROR: (TooManyRequests) Too many requests." >&2; exit 1 ;;
      *) echo "WARNING: an az warning on stderr" >&2; echo "$state"; exit 0 ;;
    esac ;;
  *" update "*)
    if [ -f "$FAKE_AZ_STATE/$name.update-denied" ]; then
      echo "ERROR: (AuthorizationFailed) The client 'c0ffee' with object id" \
        "'11111111-2222-3333-4444-555555555555' has no access over scope" \
        "'/subscriptions/0000-sub/resourceGroups/rg'." >&2
      exit 1
    fi
    echo "$name $image" >>"$FAKE_AZ_STATE/updates"
    echo "$image" >"$FAKE_AZ_STATE/$name"
    echo "rev-1"; exit 0 ;;
esac
echo "unexpected az call: $*" >&2
exit 99
"""

ROLL_JOB, ROLL_INBOX, ROLL_WEB = (
    "caj-kdcllc-dbr-prod",
    "caj-kdcllc-dbr-inbox-prod",
    "ca-kdcllc-dbr-web-prod",
)


def _roll_script() -> str:
    flow = yaml.safe_load((WORKFLOWS / "image.yaml").read_text())
    step = next(
        s for s in flow["jobs"]["push"]["steps"] if s.get("name") == "Roll the apps to this image"
    )
    return step["run"]


@pytest.fixture
def roller(tmp_path):
    """Runs the step's script in a git repo with two commits, old then new."""
    import os
    import shutil
    import subprocess

    if shutil.which("bash") is None or shutil.which("git") is None:
        pytest.skip("needs bash and git")
    repo, state, bin_ = tmp_path / "repo", tmp_path / "state", tmp_path / "bin"
    for d in (repo, state, bin_):
        d.mkdir()
    (bin_ / "az").write_text(FAKE_AZ)
    (bin_ / "az").chmod(0o755)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    shas = []
    for n in ("old", "new"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", n], check=True)
        out = subprocess.run(
            [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        )
        shas.append(out.stdout.strip())

    def run(sha, images, *, forward_only="1"):
        for name, value in images.items():
            (state / name).write_text(value.replace("{old}", shas[0]).replace("{new}", shas[1]))
        env = {
            **os.environ,
            "PATH": f"{bin_}:{os.environ['PATH']}",
            "FAKE_AZ_STATE": str(state),
            "ACR_NAME": "acrtest",
            "ORG": "kdcllc",
            "WORKLOAD": "dbr",
            "ENVIRONMENT": "prod",
            "FORWARD_ONLY": forward_only,
            "GITHUB_SHA": shas[0] if sha == "old" else shas[1],
        }
        proc = subprocess.run(
            ["bash", "-c", _roll_script()], cwd=repo, env=env, capture_output=True, text=True
        )
        updates = (state / "updates").read_text().split() if (state / "updates").exists() else []
        return proc, updates[0::2]

    return run


REG = "acrtest.azurecr.io/dbr:"


def test_roll_moves_existing_apps_and_skips_only_real_not_found(roller):
    proc, moved = roller(
        "new", {ROLL_JOB: REG + "latest", ROLL_INBOX: "missing", ROLL_WEB: "missing-group"}
    )
    assert proc.returncode == 0, proc.stderr
    assert moved == [ROLL_JOB]
    assert proc.stdout.count("does not exist yet; skipped") == 2
    assert f"Moved {ROLL_JOB}" in proc.stdout


@pytest.mark.parametrize("failure", ["denied", "throttled"])
def test_roll_fails_on_any_other_lookup_error_and_logs_only_the_code(roller, failure):
    proc, moved = roller(
        "new", {ROLL_JOB: REG + "latest", ROLL_INBOX: failure, ROLL_WEB: REG + "latest"}
    )
    assert proc.returncode != 0
    assert moved == [ROLL_JOB]  # stopped at the failed lookup, before the web app
    assert "::error::Looking up caj-kdcllc-dbr-inbox-prod failed (" in proc.stdout
    out = proc.stdout + proc.stderr
    assert "0000-sub" not in out and "c0ffee" not in out


def test_roll_fails_on_an_update_error_and_logs_only_the_code(roller, tmp_path):
    (tmp_path / "state" / f"{ROLL_INBOX}.update-denied").write_text("")
    proc, moved = roller(
        "new", {ROLL_JOB: REG + "latest", ROLL_INBOX: REG + "latest", ROLL_WEB: REG + "latest"}
    )
    assert proc.returncode != 0
    assert moved == [ROLL_JOB]  # stopped at the failed update, before the web app
    assert f"::error::Updating {ROLL_INBOX} failed (AuthorizationFailed)" in proc.stdout
    out = proc.stdout + proc.stderr
    for leak in ("0000-sub", "c0ffee", "11111111-2222", "/subscriptions/"):
        assert leak not in out, leak


def test_a_first_push_run_never_moves_an_app_back_to_an_older_commit(roller):
    images = {ROLL_JOB: REG + "{new}", ROLL_INBOX: "missing", ROLL_WEB: REG + "{old}"}
    proc, moved = roller("old", images)
    assert proc.returncode == 0, proc.stderr
    assert moved == [ROLL_WEB]  # the web app was on the same commit; the job stays on new
    assert "already runs a newer commit" in proc.stdout


def test_a_rerun_or_a_run_by_hand_rolls_back(roller):
    proc, moved = roller(
        "old",
        {ROLL_JOB: REG + "{new}", ROLL_INBOX: "missing", ROLL_WEB: REG + "{new}"},
        forward_only="0",
    )
    assert proc.returncode == 0, proc.stderr
    assert moved == [ROLL_JOB, ROLL_WEB]


def test_the_web_identity_has_no_role_on_the_jobs_and_is_given_no_job_ids():
    """Azure's job start takes an execution-template override, so a right to start a
    job is a right to run any container as the job's identity. The web UI gets none:
    its Run page only writes a request into the settings file."""
    tf = {f.relative_to(ROOT).as_posix(): _code(f) for f in (ROOT / "resources").rglob("*.tf")}
    for name, code in tf.items():
        assert "Container Apps Jobs" not in code, name
        assert "Microsoft.App/jobs" not in code, name
        for found in re.findall(r'role_definition_name\s*=\s*"([^"]+)"', code):
            assert found not in {"Contributor", "Owner"}, name
    web = "\n".join(code for name, code in tf.items() if name.startswith("resources/web/"))
    assert 'data "azurerm_resources"' not in web
    assert "caj-" not in web and "cycle_job" not in web and "inbox_job" not in web
    assert "role_assignments" not in web
    app = _block((WEB / "main.tf").read_text(), 'module "web_app"')
    assert "JOB_ID" not in app
    assert re.search(r'DBR_SENDING_ENABLED\s*=\s*"false"', app)
    assert "../../modules/role_assignments" not in (WEB / "stack-decision.md").read_text()
    # The pipeline may not grant a job role either (setup-azure.sh's condition).
    setup = (ROOT / "scripts" / "setup-azure.sh").read_text()
    assert "Container Apps Jobs" not in setup
    # No code calls Azure Resource Manager, and no web module has any way to start a
    # job: no job-start call, no management SDK, no subprocess or shell (`az`).
    for f in (ROOT / "src" / "dbr").rglob("*.py"):
        assert "management.azure.com" not in f.read_text(), f
    web_modules = sorted((ROOT / "src" / "dbr" / "web").glob("*.py"))
    assert {f.name for f in web_modules} >= {"app.py", "mailbox.py", "status.py"}
    job_start = re.compile(
        r"/start\b|begin_start|\.start\(|JobStart|jobs/|azure\.mgmt|ContainerAppsAPIClient"
        r"|containerapp|subprocess|os\.system|os\.exec|os\.spawn|create_subprocess"
        r"|DBR_\w*JOB_ID|^\s*(?:import|from)\s+(?:httpx|requests|aiohttp|urllib\.request)\b",
        re.M,
    )
    for f in web_modules:
        found = job_start.findall(f.read_text())
        assert not found, (f.name, found)
    assert not (ROOT / "src" / "dbr" / "jobs.py").exists()


def test_the_run_page_job_timeout_matches_the_jobs():
    """The Run page shows a start with no recorded end as "did not finish" after
    JOB_TIMEOUT: the jobs' replica timeout, the module default no stack overrides."""
    from dbr.household_settings import JOB_TIMEOUT

    variables = (ROOT / "modules" / "container_app_job" / "variables.tf").read_text()
    block = _block(variables, 'variable "replica_timeout_in_seconds"')
    default = re.search(r"default\s*=\s*(\d+)", block)
    assert default and int(default.group(1)) == JOB_TIMEOUT.total_seconds()
    for f in (ROOT / "resources").rglob("*.tf*"):
        assert "replica_timeout_in_seconds" not in f.read_text(), f


# --- the single resource group, the app vault name and the web custom domain ---------

KV_KEYS = ("organization_name", "resource", "environment")
GROUP_NAME = "rg-${var.resource}-${var.environment}"
DOMAIN_MODULE = ROOT / "modules" / "container_app_custom_domain"


def test_only_the_identity_stack_creates_the_group_and_the_others_read_it():
    callers = [
        f.parent.name
        for f in (ROOT / "resources").rglob("*.tf")
        if "modules/resource_group" in _code(f)
    ]
    assert callers == ["identity"]
    for stack in STACKS:
        if stack.name == "identity":
            continue
        data = _block((stack / "data.tf").read_text(), 'data "azurerm_resource_group" "this"')
        assert re.search(rf'name\s*=\s*"{re.escape(GROUP_NAME)}"', data), stack.name
        assert 'resource "azurerm_resource_group"' not in _tf(stack), stack.name
    module = _code(ROOT / "modules" / "resource_group" / "main.tf")
    assert re.search(rf'name\s*=\s*"{re.escape(GROUP_NAME)}"', module)
    assert "organization_name" not in module


def test_every_stack_decision_names_the_one_group_and_no_old_group_name_is_left():
    for stack in STACKS:
        decision = (stack / "stack-decision.md").read_text()
        assert "resource_group_name: rg-dbr-prod" in decision, stack.name
    files = [
        *(ROOT / "resources").rglob("*"),
        *(ROOT / "modules").rglob("*"),
        *(ROOT / "scripts").glob("*"),
        *WORKFLOWS.glob("*"),
    ]
    for f in files:
        if f.is_file():
            assert "rg-kdcllc-dbr" not in f.read_text(), f


def test_the_image_workflow_rolls_every_app_and_job_in_the_one_group():
    rolls = re.findall(r"(?m)^\s*roll (?:job|app) .*$", (WORKFLOWS / "image.yaml").read_text())
    assert len(rolls) == 3
    for line in rolls:
        assert line.endswith(' "rg-${WORKLOAD}-${ENVIRONMENT}"'), line


def test_the_budget_counts_exactly_the_apps_group_and_the_state_group():
    text = (MONITORING / "main.tf").read_text()
    groups = re.search(r"budget_resource_groups = \[(.*?)\]", text, re.S).group(1)
    names = [x.strip() for x in groups.replace("\n", " ").split(",") if x.strip()]
    assert names == [
        "data.azurerm_resource_group.this.name",
        '"rg-${var.organization_name}-tfstate-${var.environment}"',
    ]
    budget = _block((MONITORING / "main.tf").read_text(), 'module "budget"')
    assert "resource_group_names = local.budget_resource_groups" in budget


def test_the_app_vault_has_one_name_in_terraform_and_in_the_sign_in_script():
    vault = (ROOT / "resources" / "key-vaults" / "main.tf").read_text()
    main = _block(vault, 'module "key_vault"')
    assert re.search(r'name_segment\s*=\s*"app"', main)
    pattern = r"kv-\$\{(?:var\.)?(\w+)\}-\$\{(?:var\.)?(\w+)\}-app-\$\{(?:var\.)?(\w+)\}"
    # The container-apps stack reads it only for its address (the jobs' one search-key
    # secret); the web stack and the sign-in script name it too.
    for path in (
        WEB / "data.tf",
        ROOT / "scripts" / "setup-web-auth.sh",
    ):
        found = re.findall(pattern, path.read_text())
        assert found, path.name
        assert set(found) <= {
            ("organization_name", "resource", "environment"),
            ("ORG", "APP", "ENVIRONMENT"),
        }, path
    assert (
        'VAULT="kv-${ORG}-${APP}-app-${ENVIRONMENT}"'
        in (ROOT / "scripts" / "setup-web-auth.sh").read_text()
    )
    # The name built from the stack's own values fits Key Vault's 24 characters.
    tfvars = _code(ROOT / "resources" / "key-vaults" / "envs" / "prod.tfvars")
    parts = [re.search(rf'(?m)^{k}\s*=\s*"([^"]+)"', tfvars).group(1) for k in KV_KEYS]
    name = "-".join(["kv", parts[0], parts[1], "app", parts[2]])
    assert name == "kv-kdcllc-dbr-app-prod" and len(name) <= 24


def _resource_headers(text: str) -> list[str]:
    return [f"{a}.{b}" for a, b in re.findall(r'(?m)^resource "(\w+)" "(\w+)"', text)]


def test_the_custom_domain_goes_records_then_hostname_then_certificate_then_binding():
    text = (DOMAIN_MODULE / "main.tf").read_text()
    order = _resource_headers(text)
    assert order[:2] == ["azurerm_dns_txt_record.verification", "azurerm_dns_cname_record.this"]
    assert order[2:] == [
        "azurerm_container_app_custom_domain.this",
        "azurerm_container_app_environment_managed_certificate.this",
        "azapi_resource_action.bind_certificate",
        "azapi_resource_action.unbind_before_certificate_goes",
    ]
    domain = _block(text, 'resource "azurerm_container_app_custom_domain" "this"')
    assert "azurerm_dns_txt_record.verification" in domain
    assert "azurerm_dns_cname_record.this" in domain
    cert = _block(text, 'resource "azurerm_container_app_environment_managed_certificate" "this"')
    assert re.search(r"depends_on\s*=\s*\[azurerm_container_app_custom_domain\.this\]", cert)
    assert re.search(r'domain_control_validation\s*=\s*"CNAME"', cert)


def test_the_custom_domain_has_one_apply_and_one_destroy_action_sending_only_the_domains():
    text = _code(DOMAIN_MODULE / "main.tf")
    actions = re.findall(r'(?m)^resource "azapi_resource_action" "(\w+)"', text)
    assert len(actions) == 2
    bodies = {}
    for name in actions:
        block = _block(text, f'resource "azapi_resource_action" "{name}"')
        assert re.search(r'method\s*=\s*"PATCH"', block)
        when = re.search(r'when\s*=\s*"(\w+)"', block)
        assert when
        bodies[when.group(1)] = _block(block, "body = {")
        if when.group(1) == "destroy":
            assert re.search(
                r"depends_on\s*=\s*\[azurerm_container_app_environment_managed_certificate\.this\]",
                block,
            )
    assert sorted(bodies) == ["apply", "destroy"]
    for when, body in bodies.items():
        ingress = _block(body, "ingress = {")
        keys = re.findall(r"(?m)^\s*(\w+)\s*=", ingress)
        assert keys == ["ingress", "customDomains", "name", "bindingType"] + (
            ["certificateId"] if when == "apply" else []
        ), when
        outer = re.findall(r"(?m)^\s*(\w+)\s*=", body.replace(ingress, ""))
        assert outer == ["body", "properties", "configuration"], when
    assert '"SniEnabled"' in bodies["apply"] and '"Disabled"' in bodies["destroy"]
    assert "managed_certificate.this.id" in bodies["apply"]


def test_the_web_stack_adds_the_domain_only_after_sign_in_and_the_module_has_no_provider():
    main = (WEB / "main.tf").read_text()
    call = _block(main, 'module "web_custom_domain"')
    assert '"../../modules/container_app_custom_domain"' in call
    assert re.search(r"(?m)^\s*depends_on\s*=\s*\[module\.web_auth\]\s*$", call)
    for f in DOMAIN_MODULE.glob("*.tf"):
        assert not re.search(r'(?m)^\s*provider\s+"', _code(f)), f.name


def test_no_stack_or_module_creates_a_dns_zone_and_the_only_records_are_the_two_of_the_domain():
    records = []
    for f in [*(ROOT / "resources").rglob("*.tf"), *(ROOT / "modules").rglob("*.tf")]:
        code = _code(f)
        assert not re.search(r'resource\s+"azurerm_dns_zone"', code), f
        for kind, label in re.findall(r'(?m)^resource "(azurerm_dns_\w+_record)" "(\w+)"', code):
            block = _block(code, f'resource "{kind}" "{label}"')
            name = re.search(r"(?m)^\s*name\s*=\s*(.+)$", block).group(1)
            records.append((f.parent.name, kind, name))
    assert sorted(records) == [
        ("container_app_custom_domain", "azurerm_dns_cname_record", "var.subdomain"),
        ("container_app_custom_domain", "azurerm_dns_txt_record", '"asuid.${var.subdomain}"'),
    ]
    assert 'data "azurerm_dns_zone"' in (WEB / "data.tf").read_text()


def test_the_web_subdomain_is_one_plain_label_never_the_apex_or_the_wildcard():
    block = _block((WEB / "variables.tf").read_text(), 'variable "web_subdomain"')
    pattern = re.search(r'regex\("([^"]+)", var\.web_subdomain\)', block).group(1)
    for good in ("dbr", "a", "my-app2"):
        assert re.search(pattern, good), good
    for bad in ("@", "*", "", "*.dbr", "a.b", "-a", "a-", "DBR", "x" * 64):
        assert not re.search(pattern, bad), bad


def test_the_hostname_in_tfvars_the_script_and_the_outputs_agree():
    tfvars = _code(WEB / "envs" / "prod.tfvars")
    zone = re.search(r'(?m)^dns_zone_name\s*=\s*"([^"]+)"', tfvars).group(1)
    sub = re.search(r'(?m)^web_subdomain\s*=\s*"([^"]+)"', tfvars).group(1)
    host = f"{sub}.{zone}"
    assert host == "dbr.moedim.dev"
    script = (ROOT / "scripts" / "setup-web-auth.sh").read_text()
    assert f'WEB_HOST="{host}"' in script
    assert 'REDIRECT="https://${WEB_HOST}/.auth/login/aad/callback"' in script
    outputs = (WEB / "outputs.tf").read_text()
    url = _block(outputs, 'output "web_url"')
    redirect = _block(outputs, 'output "web_auth_redirect_uri"')
    assert 'value       = "https://${var.web_subdomain}.${var.dns_zone_name}"' in url
    assert (
        'value       = "https://${var.web_subdomain}.${var.dns_zone_name}/.auth/login/aad/callback"'
        in redirect
    )


def test_deploy_docs_cover_the_outlook_grant_disconnect_and_pending_file():
    deploy = " ".join((ROOT / "docs" / "DEPLOY.md").read_text().split())
    # The job's write grant: the flag, when to turn it on, and that the run goes on.
    assert "| `prod` environment variable | `MAIL_OAUTH_READY` | `false`" in deploy
    assert "Set the `prod` environment variable `MAIL_OAUTH_READY` to `true`" in deploy
    assert "run **Terraform Key Vaults** again" in deploy
    assert "write-back fails (printed by its type only) and the run goes on" in deploy
    # Disconnecting, and revoking at Microsoft because Key Vault keeps old versions.
    assert "**Disconnect Outlook**" in deploy
    assert "account.microsoft.com, **Privacy**, **Apps and services**" in deploy
    # The pending sign-in file on the share.
    assert "Azure Files share, where the file's 0600 mode does nothing" in deploy
    assert "device code for at most 15 minutes, deleted when the sign-in ends" in deploy
    decision = (ROOT / "resources" / "key-vaults" / "stack-decision.md").read_text()
    assert "`<mail vault id>/secrets/dbr-mail-oauth`" in decision
    assert "`MAIL_OAUTH_READY`" in decision


def test_job_identity_reads_only_the_search_key_on_the_main_vault():
    """The main vault holds the web UI's secrets: the job's identity gets one role on it,
    Secrets User on the single secret dbr-tavily-key, behind search_key_ready."""
    vault = _code(ROOT / "resources" / "key-vaults" / "main.tf")
    touching = []
    for header in re.findall(r'module "\w+"', vault):
        body = _block(vault, header)
        if "data.azurerm_user_assigned_identity.this." in body and "module.key_vault.id" in body:
            touching.append(header)
    assert touching == ['module "job_reads_search_key"']
    body = _block(vault, 'module "job_reads_search_key"')
    assert "../../modules/role_assignments" in body
    assert re.findall(r'"\$\{module\.key_vault\.id\}([^"]*)"', body) == ["/secrets/dbr-tavily-key"]
    assert re.search(r"key => scope if var\.search_key_ready\b", body)
    assert re.search(r'role_definition_name\s*=\s*"Key Vault Secrets User"', body)
    # The old vault-wide grant survives only as an empty placeholder (its module brings
    # back the provider the state needs to delete it): plural module, no scopes at all.
    old = _block(vault, 'module "job_reads_secrets"')
    assert "../../modules/role_assignments" in old
    assert re.search(r"scopes\s*=\s*\{\}", old)
    assert "module.key_vault" not in old and "var." not in old
    src = "\n".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
    assert "DBR_KEY_VAULT_URI" not in src
    apps = _tf(CONTAINER_APPS)
    assert "DBR_KEY_VAULT_URI" not in apps
    # The only main-vault data block in the container-apps stack is the address read.
    assert apps.count("-app-${var.environment}") == 1
    assert 'data "azurerm_key_vault" "app"' in apps
    # The web identity gets no role on the search key.
    web_roles = re.findall(r'module "\w+"[^{]*\{.*?\n\}\n', vault, re.S)
    for role in web_roles:
        if "data.azurerm_user_assigned_identity.web." in role:
            assert "dbr-tavily-key" not in role
    variables = (ROOT / "resources" / "key-vaults" / "variables.tf").read_text()
    assert re.search(r'variable "search_key_ready" \{.*?default\s*=\s*false', variables, re.S)


def test_search_is_on_in_terraform_while_sending_stays_off_and_no_secret_is_created():
    """The owner raised the Azure search switch (PR #24); the household switch on the
    Sightings page is still the second key. Sending is a separate gate and stays off."""
    for stack in (CONTAINER_APPS, WEB):
        text = (stack / "main.tf").read_text()
        assert re.search(r'DBR_SEARCH_ENABLED\s*=\s*"true"', text)
        assert re.search(r'DBR_SENDING_ENABLED\s*=\s*"false"', text)
    for path in (ROOT / "resources").rglob("*.tf"):
        for value in re.findall(r"DBR_SEARCH_ENABLED\s*=\s*(\S+)", _code(path)):
            assert value == '"true"', path
    for path in [*(ROOT / "resources").rglob("*.tf"), *(ROOT / "modules").rglob("*.tf")]:
        assert 'resource "azurerm_key_vault_secret"' not in path.read_text(), path


# --- the Terraform runner keeps ids out of the public Actions log -------------------

ID = "11111111-2222-3333-4444-555555555555"
FAKE_TERRAFORM = r"""#!/usr/bin/env bash
# Stands in for terraform. $FAKE_TF_MODE: ok, changes or fail.
set -u
ID="11111111-2222-3333-4444-555555555555"
case "$1" in
  plan)
    echo "  + principal_id = \"$ID\""
    echo "  + scope        = \"/subscriptions/0000-sub/resourceGroups/rg\""
    case "$FAKE_TF_MODE" in
      ok) echo "No changes. Your infrastructure matches the configuration."; exit 0 ;;
      changes) echo "Plan: 1 to add, 0 to change, 1 to destroy."; exit 2 ;;
      *) echo "│ Error: authorization failed for client $ID"; exit 1 ;;
    esac ;;
  apply)
    echo "module.x.azurerm_role_assignment.this: Creation complete after 2s" \
      "[id=/subscriptions/0000-sub/x/$ID]"
    case "$FAKE_TF_MODE" in
      fail) echo "│ Error: deleting role assignment $ID failed"; exit 1 ;;
      *) echo "Apply complete! Resources: 1 added, 0 changed, 1 destroyed."; exit 0 ;;
    esac ;;
  show)
    cat <<JSON
{"resource_changes": [
  {"address": "module.web_reads_its_secrets.azurerm_role_assignment.this[\"dbr-web-secret\"]",
   "change": {"actions": ["create"], "after": {"principal_id": "$ID"}}},
  {"address": "module.job_reads_secrets.azurerm_role_assignment.this",
   "change": {"actions": ["delete"], "before": {"principal_id": "$ID"}}},
  {"address": "module.key_vault.azurerm_key_vault.this",
   "change": {"actions": ["no-op"], "before": {"tenant_id": "$ID"}}}
 ],
 "output_changes": {"client_id": {"actions": ["update"], "after": "$ID"}}}
JSON
    exit 0 ;;
  output)
    case "$FAKE_TF_MODE" in
      fail) echo "│ Error: state could not be read" >&2; exit 1 ;;
    esac
    echo "{\"client_id\": {\"value\": \"$ID\", \"sensitive\": false}}"; exit 0 ;;
esac
echo "unexpected terraform call: $*" >&2
exit 99
"""


def _tf_step(name: str) -> str:
    flow = yaml.safe_load((WORKFLOWS / "tf-deploy-base.yaml").read_text())
    step = next(s for s in flow["jobs"]["terraform"]["steps"] if s.get("name") == name)
    return (
        step["run"]
        .replace("${{ inputs.terraform_action }}", "apply")
        .replace("${{ inputs.tfvars_file }}", "envs/prod.tfvars")
        .replace("${{ inputs.environment }}", "prod")
    )


@pytest.fixture
def tf_step(tmp_path):
    """Runs one step of the Terraform runner under `bash -e`, as Actions does, with a
    fake terraform; returns the process and what it wrote to GITHUB_OUTPUT."""
    import os
    import shutil
    import subprocess

    if shutil.which("bash") is None or shutil.which("jq") is None:
        pytest.skip("needs bash and jq")
    bin_, work = tmp_path / "bin", tmp_path / "work"
    bin_.mkdir()
    work.mkdir()
    (bin_ / "terraform").write_text(FAKE_TERRAFORM)
    (bin_ / "terraform").chmod(0o755)
    out = tmp_path / "github_output"

    def run(name: str, mode: str = "changes"):
        out.write_text("")
        env = {
            **os.environ,
            "PATH": f"{bin_}:{os.environ['PATH']}",
            "FAKE_TF_MODE": mode,
            "GITHUB_OUTPUT": str(out),
            "ENVIRONMENT_TF_VARS": "",
            "GITHUB_VARS_JSON": "{}",
            "ALERT_EMAIL_VALUE": "",
            "ALERT_EMAIL_WANTED": "false",
        }
        proc = subprocess.run(
            ["bash", "-e", "-c", _tf_step(name)], cwd=work, env=env, capture_output=True, text=True
        )
        left = sorted(p.name for p in work.iterdir() if p.suffix in (".log", ".json"))
        return proc, out.read_text(), left

    return run


def _no_ids(proc) -> None:
    text = proc.stdout + proc.stderr
    assert ID not in text and "0000-sub" not in text and "/subscriptions/" not in text


@pytest.mark.parametrize(
    ("mode", "summary", "has_changes"),
    [
        ("changes", "Plan: 1 to add, 0 to change, 1 to destroy.", "true"),
        ("ok", "No changes.", "false"),
    ],
)
def test_plan_logs_only_its_summary_line(tf_step, mode, summary, has_changes):
    proc, outputs, left = tf_step("Terraform Plan", mode)
    assert proc.returncode == 0, proc.stderr
    assert summary in proc.stdout
    assert f"has_changes={has_changes}" in outputs
    assert left == []  # the full plan output is not kept on the runner either
    _no_ids(proc)


def test_a_failed_plan_fails_the_job_and_masks_ids(tf_step):
    proc, outputs, _ = tf_step("Terraform Plan", "fail")
    assert proc.returncode != 0
    assert "exit_code=1" in outputs
    assert "Error: authorization failed for client <id>" in proc.stdout
    _no_ids(proc)


def test_show_plan_lists_addresses_and_actions_only(tf_step):
    proc, _, left = tf_step("Terraform Show Plan")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert (
        '  create  module.web_reads_its_secrets.azurerm_role_assignment.this["dbr-web-secret"]'
        in lines
    )
    assert "  delete  module.job_reads_secrets.azurerm_role_assignment.this" in lines
    assert "  update  output.client_id" in lines
    assert "module.key_vault" not in proc.stdout  # no-op left out
    assert left == []
    _no_ids(proc)


@pytest.mark.parametrize("step", ["Terraform Apply", "Terraform Destroy"])
def test_apply_logs_only_its_summary_and_fails_on_errors(tf_step, step):
    proc, _, left = tf_step(step, "changes")
    assert proc.returncode == 0, proc.stderr
    assert "Apply complete! Resources: 1 added, 0 changed, 1 destroyed." in proc.stdout
    assert "Creation complete" not in proc.stdout and left == []
    _no_ids(proc)
    proc, _, left = tf_step(step, "fail")
    assert proc.returncode != 0
    assert "Error: deleting role assignment <id> failed" in proc.stdout and left == []
    _no_ids(proc)


def test_terraform_output_prints_names_not_values(tf_step):
    proc, _, _ = tf_step("Terraform Output")
    assert proc.returncode == 0, proc.stderr
    assert "  client_id" in proc.stdout.splitlines()
    _no_ids(proc)


def test_a_failing_terraform_output_fails_the_step(tf_step):
    """``terraform output -json | jq``: without pipefail jq's success would hide it."""
    proc, _, _ = tf_step("Terraform Output", "fail")
    assert proc.returncode != 0
    _no_ids(proc)


def test_every_piped_terraform_step_sets_pipefail():
    flow = yaml.safe_load((WORKFLOWS / "tf-deploy-base.yaml").read_text())
    names = ["Terraform Plan", "Terraform Apply", "Terraform Destroy", "Terraform Output"]
    for step in flow["jobs"]["terraform"]["steps"]:
        if step.get("name") not in names:
            continue
        code = "\n".join(ln for ln in step["run"].splitlines() if not ln.strip().startswith("#"))
        assert re.search(r"[^|]\|[^|]", code), step["name"]  # it pipes
        assert re.search(r"(?m)^\s*set -o pipefail\s*$", code), step["name"]


def test_the_runner_never_prints_a_whole_plan_or_raw_outputs():
    text = _code(WORKFLOWS / "tf-deploy-base.yaml")
    assert "terraform show -no-color tfplan" not in text
    assert not re.search(r"terraform show(?! -json tfplan >plan\.json)", text)
    assert not re.search(r"(?m)^\s*terraform output\s*$", text)
    for line in re.findall(r"(?m)^\s*terraform (?:plan|apply) .*$", text):
        assert ">plan.log 2>&1" in line or ">apply.log 2>&1" in line, line


def test_web_forms_post_from_the_web_ui_own_address_only():
    """Built-in sign-in refuses a cookie-signed POST whose Origin is not an allowed
    external redirect URL (an empty 403 before the container). The web stack names only
    the web UI's own https address there."""
    main = (ROOT / "modules" / "container_app_auth" / "main.tf").read_text()
    login = _block(main, "login = {")
    assert re.search(
        r"allowedExternalRedirectUrls\s*=\s*var\.allowed_external_redirect_urls", login
    )
    variables = (ROOT / "modules" / "container_app_auth" / "variables.tf").read_text()
    var = _block(variables, 'variable "allowed_external_redirect_urls"')
    assert re.search(r"default\s*=\s*\[\]", var) and "^https://" in var
    web = _block((WEB / "main.tf").read_text(), 'module "web_auth"')
    urls = re.findall(r"allowed_external_redirect_urls\s*=\s*\[([^\]]*)\]", web)
    assert urls == ['"https://${var.web_subdomain}.${var.dns_zone_name}"']
