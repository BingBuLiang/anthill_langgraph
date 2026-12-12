"""Native model interface for environmental investigation."""

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import StructuredModel


class ModelScopingAgent:
    """Ask the Scoping role to select investigation tools."""

    def __init__(self, model: StructuredModel) -> None:
        self._model = model
        self._role = AgentRoleRegistry.from_package().get("diagnosis.scoping")

    @property
    def max_investigation_turns(self) -> int:
        return self._role.max_turns

    @property
    def handoff_timeout_seconds(self) -> int:
        assert self._role.handoff_timeout_seconds is not None
        return self._role.handoff_timeout_seconds

    @property
    def manages_model_delivery(self) -> bool:
        return getattr(self._model, "manages_model_delivery", False)

    def project_payload(self, payload: object) -> object:
        project = getattr(self._model, "project_payload", None)
        return project(payload) if project is not None else payload

    def store_scoping_interaction(
        self,
        kind: str,
        binding: dict,
        payload: dict,
        *,
        max_records: int | None,
    ) -> dict:
        archive = getattr(self._model, "store_scoping_interaction", None)
        return (
            archive(kind, binding, payload, max_records=max_records)
            if archive is not None
            else {"status": "UNAVAILABLE"}
        )

    def scoping_interaction_room(self, *, max_records: int | None) -> tuple[int | None, int] | None:
        """Return private record/byte capacity; injected models may not expose it."""
        room = getattr(self._model, "scoping_interaction_room", None)
        return None if room is None else room(max_records=max_records)

    async def propose_tools(self, messages: list[dict], tools: list[dict]) -> dict:
        method = getattr(self._model, "propose_tools", None)
        if method is None:
            raise ModelCallFailed("MODEL_TOOLS_UNSUPPORTED")
        return await method("diagnosis.scoping", self._role.instructions, messages, tools)
