"""Structured proposal boundary shared by the three diagnosis roles."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from json import JSONDecodeError, loads
from time import monotonic
from typing import Any, Protocol

from pydantic import BaseModel
from pydantic_core import to_json

from anthill.case.budget import BudgetLedger
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.exceptions import ModelCallFailed

CASE_MODEL_CALL_LIMIT = 36
CASE_MODEL_SECONDS = 480


def request_material(messages: Sequence[dict]) -> tuple[dict, tuple[dict, ...]]:
    """Read only the current Host user payload and Host tool results from the wire."""
    current = {}
    results = []
    for message in messages:
        role = message.get("role")
        if role not in {"user", "tool"}:
            continue
        if role == "user":
            current = {}
        try:
            data = loads(message["content"])
        except (KeyError, TypeError, JSONDecodeError):
            continue
        if isinstance(data, dict):
            if role == "user":
                current = data
            else:
                results.append(data)
    return current, tuple(results)


@dataclass
class ModelDelivery:
    role: str
    invocation: str
    confirm: Callable[[dict, tuple[dict, ...], str], None]
    retry: Callable[[object, int], object] | None = None
    max_retries: int | None = None
    charge: Callable[[], None] | None = None
    confirmed: bool = False
    allow_pool_batch: bool = False
    prepare: Callable[[object, Callable[[object], bool]], object] | None = None
    on_dispatch: Callable[[dict, tuple[dict, ...], str], None] | None = None

    def dispatch(self, messages: Sequence[dict]) -> None:
        if self.on_dispatch is not None:
            self.on_dispatch(*request_material(messages), self.invocation)

    def acknowledge(self, messages: Sequence[dict]) -> None:
        if not self.confirmed:
            self.confirm(*request_material(messages), self.invocation)
            self.confirmed = True


model_delivery: ContextVar[ModelDelivery | None] = ContextVar("model_delivery", default=None)


async def invoke_with_delivery[T](
    request: Awaitable[T], delivery: ModelDelivery, payload: object, *,
    managed: bool, native: bool = False,
) -> T:
    token = model_delivery.set(delivery)
    try:
        response = await request
        if not managed:
            # In-process model doubles have no Provider envelope. Only a returned
            # response acknowledges the exact projected input supplied to the double.
            messages = payload if native else [{"role": "user", "content": to_json(payload)}]
            delivery.acknowledge(messages)
        return response
    finally:
        model_delivery.reset(token)


@dataclass
class VerificationModelCall:
    """Host-owned correlation and synchronous preparation at the dispatch boundary."""

    call_id: str
    case_id: str
    goal_id: str
    assignment_ref: str
    round: int
    attempt: int
    prepare: Callable[[], object]
    instructions: Callable[[], str]
    on_dispatch: Callable[[], None]
    correction_bytes: int
    project: Callable[[object], object] = lambda value: value
    precharged: bool = False
    dispatched: bool = False


verification_model_call: ContextVar[VerificationModelCall | None] = ContextVar(
    "verification_model_call", default=None,
)


class StructuredModel(Protocol):
    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T]
    ) -> T: ...


class MeteredStructuredModel:
    """Bind model dispatch to the Case budget, deadline and visible deployment identity."""

    def __init__(
        self, model: StructuredModel, budget: BudgetLedger, deadline: float, lab_name: str | None,
    ) -> None:
        self._model = model
        self._budget = budget
        self._deadline = deadline
        self._deployment_label = None if lab_name is None else f"clab:{lab_name}"
        self._native_budget = getattr(model, "bind_case_budget", None)
        if self._native_budget is not None:
            self._native_budget(budget, deadline)

    def _model_payload(self, value: Any, field: str | None = None) -> Any:
        if isinstance(value, dict):
            return {key: self._model_payload(item, key) for key, item in value.items()}
        if isinstance(value, list):
            return [self._model_payload(item, field) for item in value]
        if isinstance(value, tuple):
            return tuple(self._model_payload(item, field) for item in value)
        if (
            self._deployment_label is not None and isinstance(value, str)
            and field in {"config_epoch", "state_epoch", "resolution_refs", "source_ref"}
            and (value.startswith(self._deployment_label + ":")
                 or value == f"inventory:{self._deployment_label}")
        ):
            return f"deployment-ref:{sha256(value.encode()).hexdigest()[:24]}"
        return value

    def project_payload(self, value: Any) -> Any:
        return self._model_payload(value)

    def remaining_calls(self) -> int:
        local = self._budget.available(BudgetResource.LLM_CALL)
        backend = getattr(self._model, "remaining_calls", lambda: None)()
        return local if backend is None else min(local, backend)

    @property
    def manages_verification_dispatch(self) -> bool:
        return getattr(self._model, "manages_verification_dispatch", False)

    @property
    def manages_model_delivery(self) -> bool:
        return getattr(self._model, "manages_model_delivery", False)

    def remaining_seconds(self) -> float:
        local = max(0.0, self._deadline - monotonic())
        backend = getattr(self._model, "remaining_seconds", lambda: None)()
        return local if backend is None else min(local, backend)

    @property
    def supports_native_tools(self) -> bool:
        supported = getattr(self._model, "supports_native_tools", None)
        return callable(getattr(self._model, "propose_tools", None)) if supported is None else supported

    async def propose_tools(
        self, role: str, instructions: str, messages: list[dict], tools: list[dict],
    ) -> dict:
        """Dispatch a native tool conversation through the case budget and projection."""
        seconds = self.remaining_seconds()
        if seconds <= 0:
            raise ModelCallFailed("LLM_CASE_DEADLINE")
        method = getattr(self._model, "propose_tools", None)
        if method is None:
            raise ModelCallFailed("MODEL_TOOLS_UNSUPPORTED")
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        if call is not None and self.manages_verification_dispatch:
            call.project = self._model_payload
        delivery = model_delivery.get()
        delegated_charge = (
            delivery.charge if delivery is not None and delivery.role == role else None
        )
        if self._native_budget is None and delegated_charge is not None:
            delegated_charge()
        elif self._native_budget is None and call is None:
            key = f"llm:{self._budget.used.get(BudgetResource.LLM_CALL, 0) + 1}"
            quota = {BudgetResource.LLM_CALL: 1}
            self._budget.reserve(key, quota)
            self._budget.commit(key, quota)
        try:
            async with timeout(seconds):
                return await method(role, instructions, self._model_payload(messages), tools)
        except TimeoutError as exc:
            raise ModelCallFailed("LLM_CASE_DEADLINE") from exc

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T],
    ) -> T:
        seconds = self.remaining_seconds()
        if seconds <= 0:
            raise ModelCallFailed("LLM_CASE_DEADLINE")
        if self._native_budget is None and role != "diagnosis.verifier":
            key = f"llm:{self._budget.used.get(BudgetResource.LLM_CALL, 0) + 1}"
            quota = {BudgetResource.LLM_CALL: 1}
            self._budget.reserve(key, quota)
            self._budget.commit(key, quota)
        try:
            async with timeout(seconds):
                if role == "diagnosis.verifier" and (call := verification_model_call.get()):
                    if self.manages_verification_dispatch:
                        call.project = self._model_payload
                projected = self._model_payload(payload)
                return await self._model.propose(role, instructions, projected, schema)
        except TimeoutError as exc:
            raise ModelCallFailed("LLM_CASE_DEADLINE") from exc
