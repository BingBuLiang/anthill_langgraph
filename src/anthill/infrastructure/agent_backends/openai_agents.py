"""OpenAI Agents SDK adapter for registered diagnosis roles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from anthill.diagnosis.agents.exceptions import AgentBackendUnavailable
from anthill.diagnosis.agents.models import AgentBlueprint

if TYPE_CHECKING:
    from agents import Agent
    from openai import AsyncOpenAI


class OpenAIAgentsFactory:
    """Build SDK agents sharing a client configured for Chat Completions."""

    def __init__(self, *, client: AsyncOpenAI | None = None) -> None:
        self._client = client

    def build(self, blueprint: AgentBlueprint) -> Agent[None]:
        """Construct an agent from its role definition without making an API request."""
        try:
            from agents import Agent, OpenAIChatCompletionsModel
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise AgentBackendUnavailable(
                "OpenAI Agents SDK could not be imported. Install the 'agents' extra."
            ) from exc

        if self._client is None:
            self._client = AsyncOpenAI()
        return Agent(
            name=blueprint.name,
            instructions=blueprint.instructions,
            model=OpenAIChatCompletionsModel(
                model=blueprint.model,
                openai_client=self._client,
            ),
        )
