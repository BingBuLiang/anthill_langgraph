"""Native model interface for environmental investigation."""

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import StructuredModel


class ModelScopingAgent:
    """Ask the Scoping role to select investigation tools."""

    def __init__(self, model: StructuredModel, *, delegated: bool = False) -> None:
        self._model = model
        self._role = AgentRoleRegistry.from_package().get("diagnosis.scoping")
        self._delegated = delegated

    @property
    def max_investigation_turns(self) -> int:
        return self._role.max_turns

    @property
    def manages_model_delivery(self) -> bool:
        return getattr(self._model, "manages_model_delivery", False)

    def project_payload(self, payload: object) -> object:
        project = getattr(self._model, "project_payload", None)
        return project(payload) if project is not None else payload

    async def propose_tools(self, messages: list[dict], tools: list[dict]) -> dict:
        method = getattr(self._model, "propose_tools", None)
        if method is None:
            raise ModelCallFailed("MODEL_TOOLS_UNSUPPORTED")
        instructions = self._role.instructions
        if self._delegated:
            instructions += ("\n\nFor a delegated investigation, use `record_lead` to persist one sourced "
                             "candidate or comparison and `record_unknown` to persist one open question "
                             "when it helps the assignment.")
        return await method("diagnosis.scoping", instructions, messages, tools)
