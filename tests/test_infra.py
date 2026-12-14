"""Guards on the Azure infrastructure. The repo is public and sending stays off."""

import re

import pytest

from .conftest import ROOT

STACKS = sorted(p for p in (ROOT / "resources").iterdir() if p.is_dir())
MODULES = sorted(p for p in (ROOT / "modules").iterdir() if p.is_dir())
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def test_six_domain_stacks():
    assert [p.name for p in STACKS] == [
        "container-apps",
        "container-registry",
        "identity",
        "key-vaults",
        "observability",
        "storage",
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
    for wf in (ROOT / ".github" / "workflows").glob("terraform-*.yaml"):
        text = wf.read_text()
        assert "terraform_action: ${{ inputs.terraform_action || 'plan' }}" in text, wf.name
        assert "AZURE_DEPLOY_ENABLED" in text, wf.name
