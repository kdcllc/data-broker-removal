"""Builds the Azure OpenAI match agent offline; no network call is made."""

import pytest

from dbr.config import Settings
from dbr.llm import build_extract_agent, build_match_agent

pytest.importorskip("agent_framework_openai")
pytest.importorskip("azure.identity.aio")


def test_no_endpoint_means_rules_only():
    assert build_match_agent(Settings.from_env({})) is None
    assert build_extract_agent(Settings.from_env({})) is None


def test_agent_builds_without_calling_azure():
    s = Settings.from_env(
        {
            "AZURE_OPENAI_ENDPOINT": "https://example-resource.openai.example.test",
            "AZURE_OPENAI_DEPLOYMENT": "match-model",
        }
    )
    agent = build_match_agent(s)
    assert agent is not None and agent.name == "match"


def test_extract_agent_builds_without_calling_azure():
    s = Settings.from_env(
        {
            "AZURE_OPENAI_ENDPOINT": "https://example-resource.openai.example.test",
            "AZURE_OPENAI_DEPLOYMENT": "match-model",
        }
    )
    agent = build_extract_agent(s)
    assert agent is not None and agent.name == "extract"


def test_inbox_agent_builds_without_calling_azure():
    from dbr.llm import build_inbox_agent

    assert build_inbox_agent(Settings.from_env({})) is None
    s = Settings.from_env(
        {
            "AZURE_OPENAI_ENDPOINT": "https://example-resource.openai.example.test",
            "AZURE_OPENAI_DEPLOYMENT": "match-model",
        }
    )
    agent = build_inbox_agent(s)
    assert agent is not None and agent.name == "inbox"
