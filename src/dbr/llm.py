"""Build the Microsoft Agent Framework match agent on Azure OpenAI.

Needs the ``azure`` extra. Signs in with a managed identity (DefaultAzureCredential), so
no key is stored anywhere. Returns None when no endpoint is configured: the workflow
then runs on rules alone.
"""

from __future__ import annotations

from typing import Any

from dbr.agents.match import MATCH_INSTRUCTIONS
from dbr.config import Settings


def build_match_agent(settings: Settings) -> Any | None:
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
    return Agent(client=client, instructions=MATCH_INSTRUCTIONS, name="match")
