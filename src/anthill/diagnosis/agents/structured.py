"""Structured proposal boundary shared by the three diagnosis roles."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
from pathlib import Path
from re import fullmatch
from time import monotonic
from typing import Any, Protocol

from pydantic import BaseModel
from pydantic_core import to_json

from anthill.diagnosis.agents.workbench import project_request
from anthill.case.budget import BudgetLedger
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.infrastructure.agent_backends.model_debug import (
    LocalGroupedInteractionArchive,
    LocalModelDebugArchive,
)

CASE_MODEL_CALL_LIMIT = 36
CASE_MODEL_SECONDS = 480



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
    """Read current delivery, not all material disclosed by native history."""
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
    return current, tuple(results)


def disclosed_materials(messages: Sequence[dict]) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """Parse the Host-authored disclosure areas of native wire."""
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
    messages: Sequence[dict], *, explicit_native: bool,
) -> list[dict]:
    """Index references on the actual wire; this index grants no delivery rights."""
    if explicit_native:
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


def _suppress_current_cognition_duplicates(current: dict, results: Sequence[dict]) -> None:
    """An exact version's current tool result need not repeat in the current Workbench."""
    workbench = current.get("context_pack", current.get("context", {}))
    feedbacks = [
        result.get("evidence_access_feedback") for result in (current, workbench, *results)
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


def _historical_tool_data(value: object) -> object:
    if isinstance(value, list):
        return [_historical_tool_data(item) for item in value]
    if not isinstance(value, dict):
        return value
    if {"observation_id", "stream", "start_byte", "end_byte", "text"} <= value.keys():
        return {
            **{key: _historical_tool_data(item) for key, item in value.items() if key != "text"},
            "text_omitted": "HISTORICAL_RAW_PAYLOAD",
        }
    return {key: _historical_tool_data(item) for key, item in value.items()}


@dataclass(frozen=True)
class NativeHistoryBatch:
    """One role's original interaction and the live proof required to disclose it."""

    invocation: str
    messages: tuple[dict, ...]
    authorize: Callable[[], None] | None
    actor: str | None = None
    _projection: tuple[dict, ...] = dataclass_field(init=False, repr=False)

    def __post_init__(self) -> None:
        batch = deepcopy(self.messages)
        if (
            not batch or batch[0].get("role") != "assistant"
            or any(item.get("role") != "tool" for item in batch[1:])
        ):
            raise ContractViolation("MODEL_WIRE_HISTORY_BATCH_INVALID")
        # A protocol-invalid assistant still belongs in the private archive, but
        # only a legal, ordered unit may be used as a native replay message.
        from anthill.diagnosis.agents.native_tools import validate_tool_history

        validate_tool_history(list(batch))
        if tuple(call["id"] for call in batch[0].get("tool_calls") or ()) != tuple(
            item["tool_call_id"] for item in batch[1:]
        ):
            raise ContractViolation("MODEL_WIRE_HISTORY_BATCH_INVALID")
        projection = [deepcopy(batch[0])]
        for message in batch[1:]:
            result = _wire_object(message)
            if result is None:
                raise ContractViolation("MODEL_WIRE_HISTORY_BATCH_INVALID")
            projected = _historical_tool_data(result)
            assert isinstance(projected, dict)
            projected["delivery_context"] = "HISTORICAL_REQUEST"
            projection.append({**message, "content": to_json(projected).decode()})
        object.__setattr__(self, "messages", batch)
        object.__setattr__(self, "_projection", tuple(projection))

    def project(self) -> tuple[dict, ...]:
        return deepcopy(self._projection)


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
    resolve_material: Callable[[dict], dict] | None = None
    allow_pool_batch: bool = False
    prepare: Callable[[object, Callable[[object], bool]], object] | None = None
    on_dispatch: Callable[[dict, tuple[dict, ...], str], None] | None = None
    on_release: Callable[[], None] | None = None
    on_transport_rejection: Callable[[str], None] | None = None
    authorize_wire: Callable[[], None] | None = None
    annotate: Callable[[dict, tuple[dict, ...]], None] | None = None
    validate_material: Callable[[dict, tuple[dict, ...]], None] | None = None
    actor: str | None = None
    current_tool_ids: tuple[str, ...] | None = None
    current_assistant_index: int | None = None
    validate_history: Callable[[Sequence[dict]], None] | None = None
    on_response: Callable[[dict], None] | None = None
    on_sent: Callable[[Sequence[dict]], None] | None = None
    history: tuple[NativeHistoryBatch, ...] | None = None
    authorize_current: Callable[[], None] | None = None
    _eligible_history: tuple[NativeHistoryBatch, ...] | None = dataclass_field(
        default=None, init=False, repr=False,
    )
    _sent_batches: tuple[NativeHistoryBatch, ...] = dataclass_field(
        default=(), init=False, repr=False,
    )
    _short_wire: tuple[dict, ...] = dataclass_field(default=(), init=False, repr=False)
    _rendered_wire: tuple[dict, ...] = dataclass_field(default=(), init=False, repr=False)
    _bound_material: tuple[dict, tuple[dict, ...]] | None = dataclass_field(
        default=None, init=False, repr=False,
    )
    _current_withheld: bool = dataclass_field(default=False, init=False, repr=False)
    _presented_workbench: dict | None = dataclass_field(default=None, init=False, repr=False)

    @property
    def explicit_native(self) -> bool:
        return self.current_tool_ids is not None

    def _current_positions(self, messages: Sequence[dict]) -> tuple[int, ...]:
        ids = self.current_tool_ids
        if self.history is None:
            return _current_tool_positions(messages, self.current_assistant_index, ids or ())
        if ids is None:
            raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
        if self._current_withheld or not ids:
            return ()
        if len(messages) < len(ids) + 2:
            raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
        assistant_index = len(messages) - len(ids) - 2
        positions = _current_tool_positions(
            messages, assistant_index - int(messages[0].get("role") == "system"), ids,
        )
        if tuple(call["id"] for call in messages[assistant_index].get("tool_calls") or ()) != ids:
            raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
        return positions

    def current_wire_results(self, messages: Sequence[dict]) -> tuple[dict, ...]:
        """Read only the current exchange; another batch may have the same provider IDs."""
        return tuple(messages[index] for index in self._current_positions(messages))

    def prepare_native_current(self, messages: Sequence[dict]) -> list[dict]:
        """Check historical eligibility before role-specific evidence planning."""
        if self.history is None:
            return list(messages)
        if self.current_tool_ids is None:
            raise ContractViolation("MODEL_WIRE_CURRENT_BATCH_INVALID")
        self._current_withheld = False
        self._sent_batches = ()
        self._rendered_wire = ()
        eligible = []
        for batch in self.history:
            if self.actor is None or batch.actor != self.actor or batch.authorize is None:
                continue
            try:
                batch.authorize()
            except DomainError:
                continue
            eligible.append(batch)
        self._eligible_history = tuple(eligible)
        if not self.current_tool_ids:
            return list(messages)
        positions = self._current_positions(messages)
        withheld = self.authorize_current is None
        if not withheld:
            try:
                assert self.authorize_current is not None
                self.authorize_current()
            except DomainError:
                withheld = True
        if withheld:
            self._current_withheld = True
            workbench = messages[-1]
            rejected = []
            for ordinal, index in enumerate(positions):
                result = _wire_object(messages[index]) or {}
                feedback = result.get("evidence_access_feedback")
                if not isinstance(feedback, dict) or feedback.get("status") != "REJECTED":
                    feedback = result
                code = feedback.get("code")
                if (
                    str(feedback.get("status", "")).upper() == "REJECTED"
                    and isinstance(code, str) and fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code)
                ):
                    rejected.append({"submission_index": ordinal, "status": "REJECTED", "code": code})
            # Keep non-content Host correction in the current Workbench; no
            # previous parameters, identity, protected result, or forged pair.
            if rejected and (payload := _wire_object(workbench)) is not None:
                payload["withheld_tool_rejections"] = rejected
                workbench = {**workbench, "content": to_json(payload).decode()}
            return [*messages[:positions[0] - 1], workbench]
        return list(messages)

    def bind_short_wire(self, messages: Sequence[dict], projected: Sequence[dict]) -> None:
        if tuple(messages[1:]) != self._rendered_wire:
            raise ContractViolation("MODEL_WIRE_HISTORY_CHANGED")
        self._short_wire = tuple(deepcopy(projected[1:]))

    def rendered_workbench(self) -> dict | None:
        """The Workbench actually presented for this confirmed native response."""
        return _wire_object(self._presented_workbench) if self.confirmed and self._presented_workbench else None

    def _check_rendered(self, messages: Sequence[dict]) -> None:
        start = int(bool(messages) and messages[0].get("role") == "system")
        sent = tuple(messages[start:])
        if sent != self._rendered_wire and (not self._short_wire or sent != self._short_wire):
            raise ContractViolation("MODEL_WIRE_HISTORY_CHANGED")

    def sent_history(self, messages: Sequence[dict]) -> tuple[NativeHistoryBatch, ...]:
        """Return only the frames selected for this exact rendered SDK wire."""
        if self.history is None:
            return ()
        self._check_rendered(messages)
        return self._sent_batches

    @property
    def eligible_history(self) -> tuple[NativeHistoryBatch, ...]:
        return self._eligible_history or ()

    def current_material(self, messages: Sequence[dict]) -> tuple[dict, tuple[dict, ...]]:
        if self._bound_material is not None:
            self._check_rendered(messages)
            return deepcopy(self._bound_material)
        if self.history is not None:
            current = (
                _wire_object(messages[-1]) if messages and messages[-1].get("role") == "user" else None
            )
            selected = tuple(
                _wire_object(message) for message in self.current_wire_results(messages)
            )
            if current is None or any(result is None for result in selected):
                raise ContractViolation("MODEL_WIRE_MATERIAL_INVALID")
            return current, tuple(result for result in selected if result is not None)
        return request_material(
            messages, current_tool_ids=self.current_tool_ids,
            current_assistant_index=self.current_assistant_index,
        )

    def render(
        self, messages: Sequence[dict], *,
        history_selection: tuple[NativeHistoryBatch, ...] | None = None,
    ) -> list[dict]:
        """Annotate the selected, encoded delivery regardless of its message layout."""
        self._short_wire = ()
        self._bound_material = None
        projected = list(messages)
        if not self.explicit_native and self.history is None:
            return projected
        if self.history is not None:
            if self._eligible_history is None:
                projected = self.prepare_native_current(projected)
            eligible = self.eligible_history
            selected = eligible if history_selection is None else history_selection
            eligible_positions = {id(batch): index for index, batch in enumerate(eligible)}
            selected_positions = [eligible_positions.get(id(batch), -1) for batch in selected]
            if -1 in selected_positions or selected_positions != sorted(set(selected_positions)):
                raise ContractViolation("MODEL_WIRE_HISTORY_AUTHORITY_REQUIRED")
            old_wire = tuple(message for batch in selected for message in batch.project())
            positions = self._current_positions(projected)
            start = positions[0] - 1 if positions else len(projected) - 1
            if any(row.get("role") != "user" for row in projected[:start]):
                raise ContractViolation("MODEL_WIRE_HISTORY_PREFIX_INVALID")
            gap: dict[str, int | list[list[int]]] = {
                reason: size for reason, size in (
                    ("authority_unavailable", sum(
                        self.actor is not None and batch.actor == self.actor
                        for batch in self.history
                    ) - len(eligible)),
                    ("input_capacity", len(eligible) - len(selected)),
                    ("current_exchange_unavailable", int(self._current_withheld)),
                ) if size
            }
            if "input_capacity" in gap:
                ranges: list[list[int]] = []
                selected_ids = {id(batch) for batch in selected}
                for ordinal, batch in enumerate(eligible, 1):
                    if id(batch) in selected_ids:
                        continue
                    if ranges and ranges[-1][1] + 1 == ordinal:
                        ranges[-1][1] = ordinal
                    else:
                        ranges.append([ordinal, ordinal])
                # Ordinals count authorized complete interactions only. Never
                # disclose an archive handle or identity for a revoked frame.
                gap["authorized_ordinals_not_expanded"] = ranges
                # Exact same-role invocation selectors for the supported GDA recall operation.
                menu = _wire_object(projected[-1]) or {}
                recall = menu.get("context_pack", {}).get("evidence_access_options", {}).get("recall")
                if (self.role == "diagnosis.general" and recall and not menu.get("final_turn")
                        and "look" in menu.get("available_tools", ())):
                    gap["recall_invocations"] = [
                        batch.invocation for batch in eligible if id(batch) not in selected_ids
                    ][:8]
            if gap:
                current = _wire_object(projected[-1])
                if current is None:
                    raise ContractViolation("MODEL_WIRE_MATERIAL_INVALID")
                current["interaction_history_omission"] = gap
                projected[-1] = {**projected[-1], "content": to_json(current).decode()}
            projected[start:start] = old_wire
            self._sent_batches = selected
            self._rendered_wire = tuple(deepcopy(projected))
        if self.annotate is None and self.history is None:
            return projected
        try:
            current, results = self.current_material(projected)
        except DomainError as exc:
            reason = str(exc).partition(":")[0]
            raise ModelCallFailed(reason, code=reason, stage="HOST_DISPATCH") from exc
        if self.history is not None:
            _suppress_current_cognition_duplicates(current, results)
        if self.annotate is not None:
            self.annotate(current, results)
        if self.current_tool_ids:
            positions = self._current_positions(projected)
            for index, data in zip(positions, results, strict=True):
                message = projected[index]
                if data != _wire_object(message):
                    projected[index] = {**message, "content": to_json(data).decode()}
        # Retain proof inputs only for this exact candidate. Re-rendering during
        # provider preflight invalidates the binding, including on a failed fit.
        return self.bind_projection(projected, current, results)

    def bind_projection(self, messages: list[dict], current: dict, results: tuple[dict, ...]) -> list[dict]:
        """Keep the checked Host material bound to precisely this SDK candidate."""
        projected = project_request(messages, current)
        self._rendered_wire = tuple(deepcopy(projected))
        self._bound_material = current, results
        return projected

    def proof_messages(self, messages: Sequence[dict]) -> list[dict]:
        current, results = self.current_material(messages)
        proof = list(messages)
        proof[-1] = {**proof[-1], "content": to_json(current).decode()}
        for index, result in zip(self._current_positions(messages), results, strict=True):
            proof[index] = {**proof[index], "content": to_json(result).decode()}
        return proof

    def check_wire_authority(self, messages: Sequence[dict]) -> None:
        try:
            if self.authorize_wire is not None:
                self.authorize_wire()
            if self.history is not None:
                for batch in self.sent_history(messages):
                    if self.actor is None or batch.actor != self.actor or batch.authorize is None:
                        raise ContractViolation("MODEL_WIRE_HISTORY_AUTHORITY_REQUIRED")
                    batch.authorize()
                if self.current_tool_ids and not self._current_withheld:
                    if self.authorize_current is None:
                        raise ContractViolation("MODEL_WIRE_HISTORY_AUTHORITY_REQUIRED")
                    self.authorize_current()
                if self.validate_material is not None:
                    for user in messages[:-1]:
                        if user.get("role") == "user":
                            parsed = _wire_object(user)
                            if parsed is None:
                                raise ContractViolation("MODEL_WIRE_MATERIAL_INVALID")
                            self.validate_material(parsed, ())
                    self.validate_material(*self.current_material(messages))
                if self.validate_history is not None:
                    self.validate_history(messages)
            elif self.explicit_native:
                # Also validate the actual identity of the explicit delivery batch.
                self.current_material(messages)
                users, results = disclosed_materials(self.proof_messages(messages))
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

    def acknowledge(
        self, messages: Sequence[dict], *, projected: Sequence[dict] | None = None,
    ) -> None:
        if not self.confirmed:
            current, results = self.current_material(messages)
            self.confirm(current, results, self.invocation)
            wire = projected if projected is not None else messages
            if wire and wire[-1].get("role") == "user":
                self._presented_workbench = dict(wire[-1])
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
    request_ref: str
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
    trace: object, api_key: str | None, *, max_records: int | None,
) -> LocalModelDebugArchive | None:
    database = getattr(getattr(trace, "store", None), "path", None)
    case_id = getattr(trace, "case_id", None)
    if database is None or not isinstance(case_id, str):
        return None
    database = Path(database)
    return LocalModelDebugArchive(
        database.with_name(f"{database.name}.model_debug"), case_id, api_key, max_records=max_records,
    )


def grouped_interaction_archive(
    trace: object, api_key: str | None, role: str, actor: str,
) -> LocalGroupedInteractionArchive | None:
    database = getattr(getattr(trace, "store", None), "path", None)
    case_id = getattr(trace, "case_id", None)
    if database is None or not isinstance(case_id, str):
        return None
    database = Path(database)
    return LocalGroupedInteractionArchive(
        database.with_name(f"{database.name}.model_debug"), case_id, actor, api_key, role=role,
    )


class MeteredStructuredModel:
    """Bind model dispatch to the Case budget, deadline and visible deployment identity."""

    def __init__(
        self, model: StructuredModel, budget: BudgetLedger, deadline: float | None, lab_name: str | None,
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
        self, kind: str, binding: dict, payload: dict, *, max_records: int | None,
    ) -> dict:
        store = getattr(self._model, "store_scoping_interaction", None)
        if store is not None:
            return store(kind, binding, payload, max_records=max_records)
        archive = self._local_scoping_archive(max_records)
        return ({"status": "ARCHIVE_UNAVAILABLE"} if archive is None
                else archive.write_scoping_interaction(kind, binding, payload))

    def _local_scoping_archive(self, max_records: int | None) -> LocalModelDebugArchive | None:
        if self._scoping_archive is None:
            self._scoping_archive = scoping_interaction_archive(
                self._trace, None, max_records=max_records,
            )
        return self._scoping_archive

    def scoping_interaction_room(self, *, max_records: int | None) -> tuple[int | None, int] | None:
        room = getattr(self._model, "scoping_interaction_room", None)
        if room is not None:
            return room(max_records=max_records)
        if getattr(self._model, "store_scoping_interaction", None) is not None:
            return None  # Explicit injection owns its archive contract.
        archive = self._local_scoping_archive(max_records)
        return (0, 0) if archive is None else archive.scoping_interaction_room()

    def grouped_interaction_archive(
        self, role: str, actor: str,
    ) -> LocalGroupedInteractionArchive | None:
        create = getattr(self._model, "grouped_interaction_archive", None)
        return create(role, actor) if create is not None else grouped_interaction_archive(
            self._trace, None, role, actor,
        )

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

    def remaining_seconds(self) -> float | None:
        local = None if self._deadline is None else max(0.0, self._deadline - monotonic())
        backend = getattr(self._model, "remaining_seconds", lambda: None)()
        if local is None:
            return backend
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
        if seconds is not None and seconds <= 0:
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
        if seconds is not None and seconds <= 0:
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
