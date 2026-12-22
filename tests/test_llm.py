"""Builds the Azure OpenAI inbox agent offline; no network call is made."""

import pytest

from dbr.config import Settings
from dbr.llm import build_inbox_agent

pytest.importorskip("agent_framework_openai")
pytest.importorskip("azure.identity.aio")


def test_inbox_agent_builds_without_calling_azure():
    assert build_inbox_agent(Settings.from_env({})) is None
    s = Settings.from_env(
        {
            "AZURE_OPENAI_ENDPOINT": "https://example-resource.openai.example.test",
            "AZURE_OPENAI_DEPLOYMENT": "inbox-model",
        }
    )
    agent = build_inbox_agent(s)
    assert agent is not None and agent.name == "inbox"


def test_match_and_extract_builders_are_gone():
    import dbr.llm

    assert not hasattr(dbr.llm, "build_match_agent")
    assert not hasattr(dbr.llm, "build_extract_agent")
