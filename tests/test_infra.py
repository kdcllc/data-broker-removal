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


def test_job_runs_check_until_the_browser_worker_exists():
    tfvars = (ROOT / "resources" / "container-apps" / "envs" / "prod.tfvars").read_text()
    assert re.search(r'job_args\s*=\s*\["check"\]', tfvars)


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
    assert "environment_tf_vars: mail_secrets_ready=MAIL_SECRETS_READY" in flow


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
    ):
        assert block in data, block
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
    # The web identity gets no vault-wide role; the job's stays as it was.
    roles = re.findall(r'module "(\w+)"', vault)
    assert roles == ["resource_group", "key_vault", "job_reads_secrets", "web_reads_its_secrets"]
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
    for stack, name in (
        ("container-apps", "mail_secrets_ready"),
        ("key-vaults", "web_secrets_ready"),
    ):
        block = _block(
            (ROOT / "resources" / stack / "variables.tf").read_text(), f'variable "{name}"'
        )
        assert re.search(r"type\s*=\s*bool", block)
        assert re.search(r"default\s*=\s*false\b", block), name
    for tfvars in (ROOT / "resources").rglob("*.tfvars"):
        text = _code(tfvars)
        assert "secrets_ready" not in text, tfvars


def test_inbox_job_exists_only_with_the_flag_and_gets_only_the_imap_secrets():
    main = (CONTAINER_APPS / "main.tf").read_text()
    inbox = _block(main, 'module "inbox_job"')
    assert re.search(r"count\s*=\s*var\.mail_secrets_ready \? 1 : 0", inbox)
    assert re.search(r"key_vault_secrets\s*=\s*local\.imap_secrets\b", inbox)
    assert re.search(r"secret_env\s*=\s*local\.imap_secret_env\b", inbox)
    assert "smtp" not in inbox.lower()
    imap = _block(main, "imap_secret_env = {")
    assert "SMTP" not in imap and '"PASSWORD"' in imap
    cycle = _block(main, 'module "cycle_job"')
    assert "imap" not in cycle.lower()  # the cycle job never reads the mailbox secrets
    assert "local.smtp_secrets" in cycle


def _secret_names(main: str, local: str, prefix: str) -> set[str]:
    """Secret names a for-expression local builds: the settings list, lower-cased."""
    body = _block(main, f"{local} = {{")
    settings = re.search(r"for setting in \[([^\]]*)\]", body)
    assert settings, local
    assert f'"DBR_{prefix.upper()}_${{setting}}"' in body
    assert f'"dbr-{prefix}-${{lower(replace(setting, "_", "-"))}}"' in body
    return {
        f"dbr-{prefix}-{name.strip().strip(chr(34)).lower().replace('_', '-')}"
        for name in settings.group(1).split(",")
    }


def test_mail_secret_names_are_the_seven_documented_ones():
    main = (CONTAINER_APPS / "main.tf").read_text()
    built = _secret_names(main, "smtp_secret_env", "smtp") | _secret_names(
        main, "imap_secret_env", "imap"
    )
    documented = {
        "dbr-smtp-host",
        "dbr-smtp-username",
        "dbr-smtp-password",
        "dbr-imap-host",
        "dbr-imap-username",
        "dbr-imap-password",
        "dbr-imap-authserv-id",
    }
    assert built == documented
    deploy = (ROOT / "docs" / "DEPLOY.md").read_text()
    for name in documented:
        assert f"`{name}`" in deploy or name in deploy, name


def test_workflows_pass_the_ready_flags_from_github_variables():
    pairs = {
        "terraform-container-apps.yaml": "mail_secrets_ready=MAIL_SECRETS_READY",
        "terraform-key-vaults.yaml": "web_secrets_ready=WEB_SECRETS_READY",
    }
    for name, pair in pairs.items():
        assert f"environment_tf_vars: {pair}" in (WORKFLOWS / name).read_text(), name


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
    assert 'roll_job "caj-${ORG}-${WORKLOAD}-${ENVIRONMENT}"' in body
    assert 'roll_job "caj-${ORG}-${WORKLOAD}-inbox-${ENVIRONMENT}"' in body
    assert 'roll_app "ca-${ORG}-${WORKLOAD}-web-${ENVIRONMENT}"' in body
    # A missing app or job is skipped, so a first deploy in the documented order works.
    assert body.count("does not exist yet; skipped") == 2
    # Still the only place that needs the prod environment and its approval.
    assert "environment: prod" in flow
