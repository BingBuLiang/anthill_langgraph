"""Structured proposal boundary shared by the three diagnosis roles."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
from pathlib import Path
from time import monotonic
from typing import Any, Protocol

from pydantic import BaseModel
from pydantic_core import to_json

from anthill.case.budget import BudgetLedger
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive

CASE_MODEL_CALL_LIMIT = 36
CASE_MODEL_SECONDS = 480
RECENT_INTERACTION_LIMIT = 3



def _wire_object(message: dict) -> dict | None:
    try:
        data = loads(message["content"])
    except (KeyError, TypeError, JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _current_tool_positions(
    messages: Sequence[dict], assistant_index: int | None, call_ids: tuple[str, ...],
) -> tuple[int, ...]:
    if not call_ids:
        return ()
    if assistant_index is None or not messages:
        raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
    start = assistant_index + int(messages[0].get("role") == "system")
    if not 0 <= start < len(messages) or messages[start].get("role") != "assistant":
        raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
    positions = []
    for index in range(start + 1, len(messages)):
        if messages[index].get("role") != "tool":
            break
        positions.append(index)
    if (
        len(set(call_ids)) != len(call_ids)
        or tuple(messages[index].get("tool_call_id") for index in positions) != call_ids
    ):
        raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
    return tuple(positions)


def request_material(
    messages: Sequence[dict], *, current_tool_ids: tuple[str, ...] | None,
    current_assistant_index: int | None = None,
) -> tuple[dict, tuple[dict, ...]]:
    """Read current delivery, not all material disclosed by native Initial history."""
    if current_tool_ids is not None:
        positions = _current_tool_positions(messages, current_assistant_index, current_tool_ids)
        current = (
            _wire_object(messages[-1]) if messages and messages[-1].get("role") == "user" else None
        )
        selected = tuple(_wire_object(messages[index]) for index in positions)
        if current is None or any(result is None for result in selected):
            raise ContractViolation("MODEL_WIRE_MATERIAL_INVALID")
        return current, tuple(result for result in selected if result is not None)
    current: dict = {}
    results = []
    for message in messages:
        role = message.get("role")
        if role not in {"user", "tool"}:
            continue
        data = _wire_object(message)
        if role == "user":
            current = data if data is not None else {}
        elif data is not None:
            results.append(data)
    recent = current.get("recent_interactions", ())
    if recent and (latest := recent[-1]).get("current_feedback") is True:
        results.extend(
            action["result"] for action in latest["actions"] if "result" in action
        )
    return current, tuple(results)


def disclosed_materials(messages: Sequence[dict]) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """Parse the Host-authored disclosure areas of native Initial wire."""
    users, results = [], []
    for message in messages:
        if message.get("role") in {"user", "tool"}:
            if (data := _wire_object(message)) is None:
                raise ContractViolation("MODEL_WIRE_MATERIAL_INVALID")
            (users if message["role"] == "user" else results).append(data)
    if not users:
        raise ContractViolation("MODEL_WIRE_MATERIAL_INVALID")
    return tuple(users), tuple(results)


def delivered_reference_identities(
    messages: Sequence[dict], *, initial_native: bool,
) -> list[dict]:
    """Index references on the actual wire; this index grants no delivery rights."""
    if initial_native:
        users, results = disclosed_materials(messages)
    else:
        current, results = request_material(messages, current_tool_ids=None)
        users = (current,)
    identities = {}
    for current in users:
        _index_reference_identities(current, results if current is users[-1] else (), identities)
    return list(identities.values())


def _index_reference_identities(current: dict, results: tuple[dict, ...], identities: dict) -> None:
    view = current.get("context_pack", current.get("context", {}))
    feedbacks = [
        feedback for item in (current, view, *results)
        if isinstance(feedback := item.get("evidence_access_feedback"), dict)
    ]

    def record(layer: str, ref: str, row: dict) -> None:
        digest = sha256(dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        identities[layer, ref, digest] = {
            "layer": layer, "ref": ref, "content_sha256": digest,
            **{key: row[key] for key in (
                "version", "version_ref", "snapshot_version", "mechanism_version", "observation_id",
            ) if key in row},
        }

    for row in (
        *view.get("evidence_summary", ()),
        *(feedback.get("normalized_evidence") or {} for feedback in feedbacks),
    ):
        if row.get("fact") and row.get("evidence_id"):
            record("normalized_evidence", row["evidence_id"], row)

    for graph in (view.get("cognition_graph") or {}, *(row.get("cognition_graph") or {} for row in feedbacks)):
        for row in graph.get("nodes", ()):
            if row.get("statement") or row.get("mechanism"):
                record("cognition", row["ref"], row)
    for row in (view.get("epistemic_state") or {}).get("hypotheses", ()):
        if row.get("mechanism"):
            record("cognition", row["ref"], row)

    for projection in (view.get("topology") or {}, *(
        row for row in feedbacks if row.get("operation") == "query_topology"
    )):
        for row in (*projection.get("nodes", ()), *projection.get("edges", ()),
                    projection.get("node"), projection.get("edge")):
            if isinstance(row, dict) and row.get("id"):
                record("topology", row["id"], row)


def compact_interactions(
    messages: Sequence[dict], recent: list[dict], known_tools: set[str], *,
    limit: int = RECENT_INTERACTION_LIMIT,
) -> list[dict]:
    """Render the current real batch as data and retain bounded outcome records."""
    current, _ = request_material(messages, current_tool_ids=None)
    names = {
        call["id"]: call["function"]["name"]
        for message in messages if message["role"] == "assistant"
        for call in message.get("tool_calls", ())
    }
    actions = []
    for message in messages:
        if message["role"] != "tool":
            continue
        call_id = message["tool_call_id"]
        name = names[call_id]
        result = loads(message["content"])
        actions.append({
            "action": name if name in known_tools else "unavailable_tool",
            "call_id": call_id,
            "status": result.get("status", "RECORDED"),
            "result": result,
        })
    workbench = current.get("context_pack", current.get("context", {}))
    feedbacks = [
        result.get("evidence_access_feedback")
        for result in (current, workbench, *(action["result"] for action in actions))
    ]
    explicit = {
        (node["ref"], node.get("version_ref")): node
        for feedback in feedbacks if isinstance(feedback, dict)
        for node in (feedback.get("cognition_graph") or {}).get("nodes", ())
        if node.get("version_ref")
    }
    for node in (
        *(workbench.get("cognition_graph") or {}).get("nodes", ()),
        *(workbench.get("epistemic_state") or {}).get("hypotheses", ()),
    ):
        if dedicated := explicit.get((node["ref"], node.get("version_ref"))):
            for field in ("mechanism", "rationale", "statement"):
                if field in dedicated and node.get(field) == dedicated[field]:
                    node.pop(field, None)
    authorized_refs = {
        row["ref"] for row in (workbench.get("cognition_graph") or {}).get("nodes", ())
        if row.get("kind") != "evidence"
    } | {
        row["capture_ref"] for row in workbench.get("observation_summary", ())
        if row.get("capture_ref")
    } | {
        row["report_ref"] for row in (
            *workbench.get("verification_reports", ()), current.get("feedback")
        ) if isinstance(row, dict) and row.get("report_ref")
    }
    slots = limit - bool(actions)
    interactions = [
        {**unit, "actions": [
            {**{key: value for key, value in item.items() if key != "refs"}, **(
                {"refs": refs} if (refs := [ref for ref in item.get("refs", ())
                                          if ref in authorized_refs]) else {}
            )}
            for item in unit["actions"]
        ]}
        for unit in (recent[-slots:] if slots > 0 else ())
    ]
    if actions:
        interactions.append({"current_feedback": True, "actions": actions})
    # The task/assignment fields already carried by the role remain in one user
    # payload. The previous assistant arguments and its free-form text stay local.
    static_keys = ("mode", "scoping_goal", "goal", "reported_symptoms", "exact_targets")
    stable = {key: current.pop(key) for key in static_keys if key in current}
    if "context_pack" in current and not stable:
        front = ("question", "diagnosis_goal", "task_constraints", "scoping_result")
        prefix = {key: workbench.pop(key) for key in front if key in workbench}
        stable["context_pack"] = {**prefix, **current.pop("context_pack")}
    current = {
        **stable, **({"recent_interactions": interactions} if interactions else {}), **current,
    }
    return [{**messages[-1], "content": to_json(current).decode()}]


def remember_interaction(current: dict, recent: list[dict], invocation: str) -> None:
    interactions = current.get("recent_interactions", ())
    if not interactions or not interactions[-1].get("current_feedback"):
        return
    actions = []
    statuses = {
        "ADMITTED", "COMMITTED", "NO_CHANGE", "EXECUTED", "OK", "PARTIAL", "REUSED",
        "ALREADY_IN_CONTEXT", "REJECTED", "SKIPPED", "STOPPED", "BLOCKED", "FAILED",
        "COMPLETED",
    }
    for row in interactions[-1]["actions"]:
        result = row["result"]
        status = str(row["status"]).upper()
        item = {"action": row["action"], "status": status if status in statuses else "RECORDED"}
        for field in ("executed", "committed", "knowledge_committed"):
            if isinstance(value := result.get(field), bool):
                item[field] = value
        refs = [
            ref for ref in (
                *(result.get("local_refs") or result.get("refs") or {}).values(),
                result.get("observation_id"), result.get("report_ref"),
            ) if isinstance(ref, str)
        ]
        if refs:
            item["refs"] = refs
        if isinstance(goal_id := result.get("goal_id"), str):
            item["issued_goal"] = goal_id
        actions.append(item)
    recent.append({"confirmed_at": invocation, "actions": actions})
    del recent[:-RECENT_INTERACTION_LIMIT]


@dataclass
class ModelDelivery:
    role: str
    invocation: str
    confirm: Callable[[dict, tuple[dict, ...], str], None]
    retry: Callable[[object, int], object] | None = None
    max_retries: int | None = None
    charge: Callable[[], None] | None = None
    retry_available: Callable[[], bool] | None = None
    confirmed: bool = False
    allow_pool_batch: bool = False
    prepare: Callable[[object, Callable[[object], bool]], object] | None = None
    on_dispatch: Callable[[dict, tuple[dict, ...], str], None] | None = None
    on_release: Callable[[], None] | None = None
    on_transport_rejection: Callable[[str], None] | None = None
    recent: list[dict] | None = None
    known_tools: set[str] | None = None
    authorize_wire: Callable[[], None] | None = None
    annotate: Callable[[dict, tuple[dict, ...]], None] | None = None
    validate_material: Callable[[dict, tuple[dict, ...]], None] | None = None
    actor: str | None = None
    current_tool_ids: tuple[str, ...] | None = None
    current_assistant_index: int | None = None
    validate_history: Callable[[Sequence[dict]], None] | None = None
    on_response: Callable[[dict], None] | None = None
    on_sent: Callable[[Sequence[dict]], None] | None = None

    @property
    def initial_native(self) -> bool:
        return self.current_tool_ids is not None

    def current_material(self, messages: Sequence[dict]) -> tuple[dict, tuple[dict, ...]]:
        return request_material(
            messages, current_tool_ids=self.current_tool_ids,
            current_assistant_index=self.current_assistant_index,
        )

    def render(
        self, messages: Sequence[dict], *, known_tools: set[str] | None = None,
        limit: int = RECENT_INTERACTION_LIMIT,
    ) -> list[dict]:
        """Annotate the selected, encoded delivery regardless of its message layout."""
        projected = list(messages)
        if self.recent is not None:
            projected = compact_interactions(
                messages, self.recent, (self.known_tools or set()) | (known_tools or set()),
                limit=limit,
            )
        elif not self.initial_native:
            return projected
        if self.annotate is None:
            return projected
        try:
            current, results = self.current_material(projected)
        except DomainError as exc:
            reason = str(exc).partition(":")[0]
            raise ModelCallFailed(reason, code=reason, stage="HOST_DISPATCH") from exc
        self.annotate(current, results)
        if self.current_tool_ids:
            positions = _current_tool_positions(
                projected, self.current_assistant_index, self.current_tool_ids,
            )
            for index, data in zip(positions, results, strict=True):
                message = projected[index]
                if data != _wire_object(message):
                    projected[index] = {**message, "content": to_json(data).decode()}
        projected[-1] = {**projected[-1], "content": to_json(current).decode()}
        return projected

    def check_wire_authority(self, messages: Sequence[dict]) -> None:
        try:
            if self.authorize_wire is not None:
                self.authorize_wire()
            if self.initial_native:
                # Also validate the actual identity of the explicit delivery batch.
                self.current_material(messages)
                users, results = disclosed_materials(messages)
                if self.validate_material is not None:
                    for current in users:
                        self.validate_material(current, results if current is users[-1] else ())
                if self.validate_history is not None:
                    self.validate_history(messages)
                elif any(row.get("role") in {"assistant", "tool"} for row in messages):
                    raise ContractViolation("MODEL_WIRE_HISTORY_AUTHORITY_REQUIRED")
            elif self.validate_material is not None:
                self.validate_material(*self.current_material(messages))
        except DomainError as exc:
            reason = str(exc).partition(":")[0]
            raise ModelCallFailed(reason, code=reason, stage="HOST_DISPATCH") from exc
        except TimeoutError as exc:
            raise ModelCallFailed(
                "LLM_CASE_DEADLINE", code="LLM_CASE_DEADLINE", stage="HOST_DISPATCH",
            ) from exc

    def record_wire(self, messages: Sequence[dict]) -> None:
        """Record finalized disclosure before transport/debit; this is not confirmation."""
        if self.on_sent is not None:
            self.on_sent(deepcopy(messages))

    def dispatch(self, messages: Sequence[dict]) -> None:
        if self.on_dispatch is not None:
            self.on_dispatch(*self.current_material(messages), self.invocation)

    def record_response(self, response: dict) -> None:
        if self.on_response is not None:
            # Include application-level content and preserve the exact argument strings.
            # Provider extensions such as reasoning_content are not public history.
            self.on_response(deepcopy({key: value for key, value in response.items() if key in {
                "role", "content", "tool_calls", "refusal", "name", "annotations", "audio",
                "function_call",
            }}))

    def release(self) -> None:
        if self.on_release is not None and not self.confirmed:
            self.on_release()

    def acknowledge(self, messages: Sequence[dict]) -> None:
        if not self.confirmed:
            current, results = self.current_material(messages)
            self.confirm(current, results, self.invocation)
            if self.recent is not None:
                remember_interaction(current, self.recent, self.invocation)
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
            if isinstance(response, dict):
                delivery.record_response(response)
            delivery.acknowledge(messages)
        return response
    except Exception:
        delivery.release()
        raise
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


def scoping_interaction_archive(
    trace: object, api_key: str | None, *, max_records: int,
) -> LocalModelDebugArchive | None:
    database = getattr(getattr(trace, "store", None), "path", None)
    case_id = getattr(trace, "case_id", None)
    if database is None or not isinstance(case_id, str):
        return None
    database = Path(database)
    return LocalModelDebugArchive(
        database.with_name(f"{database.name}.model_debug"), case_id, api_key, max_records=max_records,
    )


class MeteredStructuredModel:
    """Bind model dispatch to the Case budget, deadline and visible deployment identity."""

    def __init__(
        self, model: StructuredModel, budget: BudgetLedger, deadline: float, lab_name: str | None,
        *, trace: object | None = None,
    ) -> None:
        self._model = model
        self._budget = budget
        self._deadline = deadline
        self._deployment_label = None if lab_name is None else f"clab:{lab_name}"
        self._trace = trace
        self._scoping_archive: LocalModelDebugArchive | None = None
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

    def store_scoping_interaction(
        self, kind: str, binding: dict, payload: dict, *, max_records: int,
    ) -> dict:
        store = getattr(self._model, "store_scoping_interaction", None)
        if store is not None:
            return store(kind, binding, payload, max_records=max_records)
        archive = self._local_scoping_archive(max_records)
        return ({"status": "ARCHIVE_UNAVAILABLE"} if archive is None
                else archive.write_scoping_interaction(kind, binding, payload))

    def _local_scoping_archive(self, max_records: int) -> LocalModelDebugArchive | None:
        if self._scoping_archive is None:
            self._scoping_archive = scoping_interaction_archive(
                self._trace, None, max_records=max_records,
            )
        return self._scoping_archive

    def scoping_interaction_room(self, *, max_records: int) -> tuple[int, int] | None:
        room = getattr(self._model, "scoping_interaction_room", None)
        if room is not None:
            return room(max_records=max_records)
        if getattr(self._model, "store_scoping_interaction", None) is not None:
            return None  # Explicit injection owns its archive contract.
        archive = self._local_scoping_archive(max_records)
        return (0, 0) if archive is None else archive.scoping_interaction_room()

    def remaining_calls(self) -> int:
        local = self._budget.available(BudgetResource.LLM_CALL)
        backend = getattr(self._model, "remaining_calls", lambda: None)()
        return local if backend is None else min(local, backend)

    def role_call_limit(self, role: str) -> int | None:
        limit = getattr(self._model, "role_call_limit", None)
        return limit(role) if limit is not None else None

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
