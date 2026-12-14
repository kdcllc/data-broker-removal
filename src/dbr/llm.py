"""Build the Microsoft Agent Framework agents on Azure OpenAI.

Needs the ``azure`` extra. Signs in with a managed identity (DefaultAzureCredential), so
no key is stored anywhere. Each builder returns None when no endpoint is configured:
matching and the inbox then run on rules alone, and the browser searcher uses selector
flows only.
"""

from __future__ import annotations

from typing import Any

from dbr.agents.inbox import INBOX_INSTRUCTIONS
from dbr.agents.match import MATCH_INSTRUCTIONS
from dbr.config import Settings
from dbr.search.extract import EXTRACT_INSTRUCTIONS


def _build_agent(settings: Settings, instructions: str, name: str) -> Any | None:
    if not (settings.azure_openai_endpoint and settings.azure_openai_deployment):
        return None
    from agent_framework import Agent
    from agent_framework.openai import OpenAIChatCompletionClient
    from azure.identity.aio import DefaultAzureCredential

    client = OpenAIChatCompletionClient(
        model=settings.azure_openai_deployment,
        azure_endpoint=settings.azure_openai_endpoint,
        credential=DefaultAzureCredential(),
    )
    return Agent(client=client, instructions=instructions, name=name)


def build_match_agent(settings: Settings) -> Any | None:
    return _build_agent(settings, MATCH_INSTRUCTIONS, "match")


def build_extract_agent(settings: Settings) -> Any | None:
    """Reads listings off a results page when a flow has no selectors."""
    return _build_agent(settings, EXTRACT_INSTRUCTIONS, "extract")


def build_inbox_agent(settings: Settings) -> Any | None:
    """Classifies broker replies the inbox rules could not place. Their subject and up to
    ``MODEL_TEXT_CAP`` characters of text are sent to the owner's Azure OpenAI
    deployment; the answer never opens a link."""
    return _build_agent(settings, INBOX_INSTRUCTIONS, "inbox")
