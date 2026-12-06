"""Host admission and bounded dispatch for the existing Scoping Agent."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from json import dumps, loads
from math import isfinite
from sqlite3 import Error as SQLiteError

from pydantic import JsonValue, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.references import ReferenceIssue
from anthill.contracts.case import TaskContract
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource, ObjectType
from anthill.contracts.errors import BudgetExceeded, ContractViolation, PermissionDenied
from anthill.contracts.evidence_access import EvidenceAction, InspectMaterialAction
from anthill.contracts.paths import PathGoal, PathKind
from anthill.contracts.relations import NetworkRelation, object_fingerprint
from anthill.contracts.scoping import (
    ScopingDiscoveryUpdate,
    ScopingGoal,
    ScopingInspectEvidence,
    ScopingResult,
    ScopingReturnResult,
)
from anthill.contracts.scoping_discovery import DiscoveryRecord
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    argument_failure,
    compact_model_context,
    error_result,
    exposed_tools,
    rejected_exchange,
    tool_arguments,
    tool_calls,
    tool_failure,
    tool_result,
)
from anthill.diagnosis.agents.structured import ModelDelivery, invoke_with_delivery
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.diagnosis.scoping.native_tools import (
    ScopingToolAvailability,
    scoping_native_action,
    scoping_native_tools,
)
from anthill.knowledge.skills import SkillSessionState
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.raw_outputs import MAX_WINDOW_BYTES


def _scoping_context_view(context: ContextPack) -> dict:
    view = context.model_dump(mode="json", exclude_defaults=True, exclude={
        "hypothesis_lineage": True,
        "epistemic_state": True,
        "finding_summary": True,
        "task_constraints": {"readable_devices"},
    })
    compact_model_context(view)
    view.get("task_constraints", {}).pop("allowed_operations", None)
    # This host bookkeeping stage does not describe the Scoping assignment.
    view.pop("budget_stage", None)
    network = view.get("network_context", {})
    relations = {
        row["relation"]["relation_id"]: row["relation"]
        for row in network.get("relevant_relations", [])
    }
    for group in network.get("relation_groups", []):
        sources = group.get("sources", [])
        if len(sources) != 1:
            continue
        relation = relations.get(sources[0].get("record_ref"))
        if relation and all(group.get(key) == relation.get(key) for key in (
            "relation_type", "source_object", "target_object"
        )):
            # The source reference uniquely identifies the retained full relation.
            for key in ("relation_type", "source_object", "target_object"):
                group.pop(key, None)
    return view


SCOPING_ROLE = "diagnosis.scoping"
MAX_READS = 4
MAX_ACCESSES = 12
MAX_NO_PROGRESS = 2
INITIAL_DIAGNOSIS_READ_RESERVE = 2
SCOPING_SECONDS = 60
RESULT_RELATION_LIMIT = 16
MAX_CLOSING_TURNS = 2
_FINAL_GUIDANCE = "This is the last request. Use return_result, with an optional small sourced update."
_EVIDENCE_BUDGET_ERRORS = {
    f"{resource.value}_EXHAUSTED": resource
    for resource in (
        BudgetResource.MODEL_RAW_BYTES, BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES,
    )
}


def _scoping_issue(
    code: str, *, reason: str | None = None, **extra: JsonValue,
) -> dict[str, JsonValue]:
    """Host-owned Scoping admission feedback. Callers read `code`, not a prefix string."""
    payload: dict[str, JsonValue] = {
        "stage": "HOST_ADMISSION",
        "code": code,
        "reason": reason or code,
    }
    payload.update(extra)
    return payload


def _issue_code(feedback: JsonValue | None) -> str | None:
    if isinstance(feedback, dict):
        code = feedback.get("code")
        return str(code) if isinstance(code, str) else None
    if isinstance(feedback, str) and feedback:
        return feedback.partition(":")[0]
    return None


@dataclass(frozen=True, slots=True)
class InitialScopingLimits:
    max_reads: int = MAX_READS
    max_turns: int = 6
    max_accesses: int = 8
    max_raw_bytes: int = 8192
    seconds: float = SCOPING_SECONDS
    max_no_progress: int = MAX_NO_PROGRESS

    def __post_init__(self) -> None:
        if min(self.max_reads, self.max_turns, self.max_accesses, self.max_raw_bytes) < 0:
            raise ValueError("Initial Scoping limits must be nonnegative")
        if not isfinite(self.seconds) or self.seconds <= 0 or self.max_no_progress < 1:
            raise ValueError("Initial Scoping needs positive time and no-progress limits")


def derive_path_goal(goal: ScopingGoal) -> PathGoal | None:
    """Derive only unambiguous, explicitly identified structural endpoints."""
    objects = goal.known_objects
    if len(objects) != 2 or objects[0] == objects[1]:
        return None
    start, target = objects
    if start.object_type == target.object_type == ObjectType.DEVICE:
        return PathGoal(kind=PathKind.TOPOLOGICAL, start=start, target=target)
    if start.object_type == ObjectType.BGP_PEER and target.object_type == ObjectType.PREFIX_LIST:
        name = target.identity.get("name")
        device = target.identity.get("device")
        if not name or not device or device.upper() != start.identity.get("device", "").upper():
            return None
        stage = target.identity.get("stage")
        if stage not in (None, "bgp_import", "bgp_export"):
            return None
        return PathGoal(
            kind=PathKind.CONFIGURATION_DEPENDENCY, start=start,
            target_prefix_list=name, policy_stage=stage,
        )
    return None


def scoping_goal_key(goal: ScopingGoal) -> str:
    data = goal.model_dump(mode="json", exclude={
        "mode", "observation_refs", "span_refs", "relation_refs", "evidence_refs",
    })
    if goal.path_goal is not None:
        data = {"path_goal": data["path_goal"]}
    data["boundary_devices"] = sorted({item.upper() for item in goal.boundary_devices})
    if goal.path_goal is not None:
        data["hypothesis_refs"] = sorted(set(goal.hypothesis_refs))
        return dumps(data, sort_keys=True)
    data["known_objects"] = sorted(
        dumps(obj.model_dump(mode="json"), sort_keys=True) for obj in goal.known_objects
    )
    data["structural_unknowns"] = sorted({item.strip() for item in goal.structural_unknowns})
    data["hypothesis_refs"] = sorted(set(goal.hypothesis_refs))
    return dumps(data, sort_keys=True)


def validate_scoping_goal(
    goal: ScopingGoal,
    task: TaskContract,
    hypothesis_refs: Collection[str],
    observation_refs: Collection[str],
    relation_refs: Collection[str],
    evidence_refs: Collection[str],
    access: EvidenceAccess | None,
) -> None:
    devices = {name.upper() for name in goal.boundary_devices}
    if not all(task.can_read(device) for device in devices):
        raise ContractViolation("SCOPING_BOUNDARY_NOT_AUTHORIZED")
    if not any(obj.identity.get("device", "").upper() in devices for obj in goal.known_objects):
        raise ContractViolation("SCOPING_REQUIRES_KNOWN_ANCHOR")
    if not set(goal.hypothesis_refs) <= set(hypothesis_refs):
        raise ContractViolation("SCOPING_UNKNOWN_HYPOTHESIS")
    if not set(goal.observation_refs) <= set(observation_refs):
        raise ContractViolation("SCOPING_INVALID_OBSERVATION_REF")
    if not set(goal.relation_refs) <= set(relation_refs):
        raise ContractViolation("SCOPING_INVALID_RELATION_REF")
    if not set(goal.evidence_refs) <= set(evidence_refs):
        raise ContractViolation("SCOPING_INVALID_EVIDENCE_REF")
    if any(access is None or not access.has_span(ref) for ref in goal.span_refs):
        raise ContractViolation("SCOPING_INVALID_SPAN_REF")


async def investigate_structure(
    *,
    agent: ModelScopingAgent,
    delegation_id: str,
    goal: ScopingGoal,
    pack: Callable[[], ContextPack],
    read: Callable[[DiagnosisReadProposal | CliReadProposal, bool], Awaitable[
        tuple[bool, JsonValue | None] | tuple[bool, JsonValue | None, str]
    ]],
    load_skill: Callable[[SkillLoadProposal], tuple[bool, str | None]],
    access: EvidenceAccess | None,
    budget: BudgetLedger,
    submit: Callable[[ScopingDiscoveryUpdate, Collection[str]], dict[str, JsonValue]] | None = None,
    evidence_delivered: Callable[[Collection[str]], None] = lambda _: None,
    remaining_calls: Callable[[], int | None],
    seconds: Callable[[], float],
    audit: Callable[[str, dict[str, JsonValue]], None],
    limits: InitialScopingLimits | None = None,
    check_retry: Callable[[], None] = lambda: None,
    charge_model_call: Callable[[], None] | None = None,
    remaining_reads: Callable[[], int] | None = None,
    current_read_operations: Callable[[], dict[str, list[str]]] | None = None,
    material_refs: Callable[[], Collection[str]] | None = None,
) -> tuple[ScopingReturnResult | None, str, int]:
    """Execute one serial assignment against the remaining global budget."""
    initial_reads = budget.used.get(BudgetResource.NETWORK_READ, 0)

    def reads_available() -> int:
        if remaining_reads is not None:
            return max(0, remaining_reads())
        return min(
            max(0, budget.available(BudgetResource.NETWORK_READ) - reserved_reads),
            max(0, max_reads - (budget.used.get(BudgetResource.NETWORK_READ, 0) - initial_reads)),
        )

    devices = {name.upper() for name in goal.boundary_devices}
    no_progress = accesses = calls = 0
    feedback: JsonValue | None = None
    messages: list[dict] = []
    retrieved: set[str] = set()
    pending_tool_deliveries = []
    pending_hints = []
    progress_snapshot: dict[str, JsonValue] = {}
    rounds_without_discovery = 0
    repair_only = False
    closing_turns = 0
    max_rounds = limits.max_turns if limits else agent.max_investigation_turns
    max_reads = limits.max_reads if limits else MAX_READS
    max_accesses = limits.max_accesses if limits else MAX_ACCESSES
    max_no_progress = limits.max_no_progress if limits else MAX_NO_PROGRESS
    reserved_calls = 3 if limits else 1
    reserved_reads = INITIAL_DIAGNOSIS_READ_RESERVE if limits else 0

    def closing_available() -> bool:
        return submit is not None and closing_turns < MAX_CLOSING_TURNS and (
            repair_only or (
                access is not None and access.allow_text and access.raw_turn_capacity() == 0
            )
        )

    def skip_budget(invocation: str, tool_id: str, resource: BudgetResource) -> dict[str, JsonValue]:
        code = "SKIPPED_BUDGET_EXHAUSTED"
        skipped = {"status": "SKIPPED", "code": code, "resource": resource.value}
        messages.append(tool_result(tool_id, skipped))
        audit("scoping_tool_result", {"invocation": invocation, "tool_call_id": tool_id, **skipped})
        return _scoping_issue(code, resource=resource.value)

    while calls < max_rounds:
        if seconds() <= 0:
            return None, "SCOPING_DEADLINE", calls
        remaining = remaining_calls()
        if remaining is not None and remaining <= reserved_calls:
            return None, "DIAGNOSIS_MODEL_CALL_RESERVED", calls

        context = pack()
        reference_snapshot = frozenset(material_refs()) if material_refs is not None else None
        prepared = access.take_feedback() if access else None
        reads_left = reads_available()
        accesses_left = min(
            access.available(BudgetResource.EVIDENCE_ACCESS) if access else 0,
            max_accesses - accesses,
        )
        raw_remaining = access.raw_turn_capacity() if access else None
        future_turns = min(
            max_rounds - calls - 1,
            remaining - reserved_calls - 1 if remaining is not None else max_rounds,
        )
        last_turn = future_turns == 0
        closing = closing_available() or (
            last_turn and (_issue_code(feedback) or "").startswith("DISCOVERY_")
        )
        if closing:
            closing_turns += 1
        calls += 1
        audit("scoping_input", {
            "round": calls,
            "invocation_id": f"{delegation_id}:{calls}",
            "scope_revision": context.investigation_scope.revision,
            "network_revision": context.network_context.revision,
            "observation_refs": [row.observation_id for row in context.observation_summary],
            "evidence_refs": [row.evidence_id for row in context.evidence_summary],
            "span_refs": [row.span_id for row in context.retained_spans],
            "relation_refs": [row.relation.relation_id
                              for row in context.network_context.relevant_relations],
            "candidate_refs": [row.ref for row in context.network_context.discoveries
                               if row.kind == "CANDIDATE"],
        })
        try:
            async with timeout(max(0, seconds())):
                payload = {
                    "delegation_id": delegation_id,
                    "mode": goal.mode,
                    "scoping_goal": goal.model_dump(
                        mode="json",
                        exclude_defaults=True,
                        exclude={"hypothesis_refs", "mode", "boundary_devices"},
                    ),
                    "authorized_boundary_devices": sorted(devices),
                    "context_pack": _scoping_context_view(context),
                    "remaining_network_reads": reads_left,
                    "remaining_evidence_accesses": accesses_left,
                    "remaining_model_turns": future_turns,
                    "remaining_seconds": max(0, seconds()),
                    "remaining_raw_bytes": raw_remaining,
                    "phase": "CLOSING" if closing or last_turn else "INVESTIGATING",
                    "prior_raw_coverage": [
                        coverage
                        for row in context.observation_summary
                        if any(ref.stream == "stdout" for ref in row.raw_output_refs)
                        and (coverage := access.stdout_coverage(row.observation_id)) is not None
                        and coverage["unread_ranges"]
                    ]
                    if access and not closing
                    else [],
                    "progress": {
                        **progress_snapshot, **({"closing_guidance": _FINAL_GUIDANCE} if last_turn else {}),
                    },
                    "admission_feedback": feedback,
                }
                operations = context.authorized_investigation.get("network_read_operations_by_device", {})
                device_operations = {
                    name: frozenset(op for op in ops if op != "READ_CLI")
                    for name, ops in operations.items() if ops
                }
                availability = ScopingToolAvailability(
                    historical_available=goal.mode != "INITIAL_SCOPE",
                    device_operations=device_operations,
                    network_reads_available=reads_left > 0,
                    discovery_available=submit is not None,
                    cli_available=any("READ_CLI" in ops for ops in operations.values()) and (
                        access is None or access.raw_turn_capacity() > 0
                    ),
                    cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                    evidence_available=accesses_left > 0,
                    relations_available=bool(access and getattr(access, "relations", None) is not None),
                    skills_available=True,
                )
                if closing:
                    availability = replace(availability, network_reads_available=False,
                                           evidence_available=False, skills_available=False)
                # Preserve the complete latest tool exchange, including parallel calls.
                last_assistant = next(
                    (index for index in range(len(messages) - 1, -1, -1)
                     if messages[index].get("role") == "assistant"),
                    None,
                )
                messages = messages[last_assistant:] if last_assistant is not None else []
                messages.append({"role": "user", "content": dumps(agent.project_payload(payload), ensure_ascii=False)})
                invocation = f"{delegation_id}:{calls}"

                def prepare(wire: object, fits: Callable[[object], bool]) -> object:
                    assert isinstance(wire, list)
                    if access is None:
                        return wire
                    try:
                        check_retry()
                    except ContractViolation as exc:
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED") from exc
                    projected = [dict(message) for message in wire]
                    by_call = {message["tool_call_id"]: message for message in projected
                               if message["role"] == "tool"}
                    entries = []

                    def include(message: dict, result: dict, *, direct: bool = False) -> None:
                        content = loads(message["content"])
                        target = content["context_pack"] if direct else content
                        target["evidence_access_feedback"] = result
                        entries.append((message, content, result))

                    if prepared is not None:
                        direct = access.prepare_delivery(prepared, delivery.invocation + ":direct")
                        include(projected[-1], direct, direct=True)
                    for index, (message, state) in enumerate(pending_tool_deliveries):
                        checked = access.revalidate_detached(
                            state, f"{delivery.invocation}:tool:{index}",
                        )[0]
                        if checked.get("windows"):
                            checked = {**checked, "windows": [
                                {**window, "tool_call_id": message["tool_call_id"]}
                                for window in checked["windows"]
                            ]}
                        include(by_call[message["tool_call_id"]], checked)
                    for message, observation_id in pending_hints:
                        sent = by_call[message["tool_call_id"]]
                        content = loads(sent["content"])
                        hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                        content["evidence_access_feedback"] = (
                            {**content["evidence_access_feedback"], "archive": hint} if hint else
                            {"status": "REJECTED", "code": "EVIDENCE_NOT_AUTHORIZED"}
                        )
                        sent["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
                    current = next((content for message, content, _ in entries if message is projected[-1]),
                                   None)
                    if current is None:
                        current = loads(projected[-1]["content"])

                    def encode(windows: list[dict]) -> list[dict]:
                        if windows:
                            current["evidence_working_set"] = windows
                        else:
                            current.pop("evidence_working_set", None)
                        for message, content, _ in entries:
                            message["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
                        projected[-1]["content"] = dumps(agent.project_payload(current), ensure_ascii=False)
                        return projected

                    windows = access.select_working_set(
                        [result for _, _, result in entries],
                        fits=lambda windows: fits(encode(windows)), terminal=closing and raw_remaining == 0,
                    )
                    return encode(windows)

                def dispatch(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    if access:
                        access.dispatch_working_set(
                            invocation, current.get("evidence_working_set", []),
                            feedbacks=[row for row in (
                                current.get("context_pack", {}).get("evidence_access_feedback"),
                                *(result.get("evidence_access_feedback") for result in tool_results),
                            ) if isinstance(row, dict)],
                        )

                def confirm(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    wire = current.get("context_pack", {})
                    direct = wire.get("evidence_access_feedback")
                    batch = [row["evidence_access_feedback"] for row in tool_results
                             if isinstance(row.get("evidence_access_feedback"), dict)]
                    if access:
                        access.confirm_working_set(invocation, current.get("evidence_working_set", []))
                        access.delivered(direct, invocation)
                        for row in batch:
                            access.delivered(row, invocation)
                    sent_evidence = {row["evidence_id"] for row in wire.get("evidence_summary", [])
                                     if row.get("fact")}
                    retrieved.update(
                        row.evidence_id for row in context.evidence_summary
                        if row.evidence_id in sent_evidence
                        and row.active and row.epoch_match is EpochMatch.MATCH
                        and row.fact.get("kind") != "raw_cli"
                    )
                    for sent in ([direct] if isinstance(direct, dict) else []) + batch:
                        normalized = sent.get("normalized_evidence")
                        if (
                            isinstance(normalized, dict) and normalized.get("fact")
                            and sent.get("active") is True and sent.get("epoch_match") == "MATCH"
                        ):
                            retrieved.add(normalized["evidence_id"])
                    evidence_delivered(retrieved)
                    if wire.get("knowledge_slices"):
                        audit("scoping_knowledge_delivered", {
                            "invocation": invocation,
                            "knowledge_refs": [SkillSessionState.canonical_ref(item)
                                               for item in context.knowledge_slices],
                        })

                def retry(wire: object, _attempt: int) -> object:
                    nonlocal calls, closing_turns
                    left = remaining_calls()
                    if calls >= max_rounds or (left is not None and left <= reserved_calls):
                        raise ModelCallFailed("SCOPING_MODEL_RETRY_LIMIT")
                    if closing and closing_turns >= MAX_CLOSING_TURNS:
                        raise ModelCallFailed("SCOPING_CLOSING_LIMIT")
                    try:
                        check_retry()
                    except ContractViolation as exc:
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED") from exc
                    latest = pack()
                    if any(getattr(latest, field) != getattr(context, field) for field in (
                        "task_constraints", "investigation_scope", "target_epochs",
                        "authorized_investigation", "observation_summary", "evidence_summary",
                        "retained_spans", "network_context",
                    )):
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED")
                    assert isinstance(wire, list)
                    calls += 1
                    if closing:
                        closing_turns += 1
                    invocation = f"{delegation_id}:{calls}"
                    delivery.invocation = invocation
                    user_message = loads(wire[-1]["content"])
                    turns_left = min(max_rounds - calls, left - reserved_calls - 1 if left is not None else max_rounds)
                    user_message["remaining_model_turns"] = turns_left
                    if turns_left == 0:
                        user_message["phase"] = "CLOSING"
                        user_message["progress"]["closing_guidance"] = _FINAL_GUIDANCE
                    wire = [*wire[:-1], {**wire[-1], "content": dumps(user_message, ensure_ascii=False)}]
                    return wire

                delivery = ModelDelivery(
                    SCOPING_ROLE, invocation, confirm, retry=retry, max_retries=1,
                    charge=charge_model_call, prepare=prepare, on_dispatch=dispatch,
                )
                tools = scoping_native_tools(availability)
                managed = agent.manages_model_delivery
                if not managed:
                    messages = prepare(messages, lambda _: True)
                    delivery.dispatch(messages)
                assistant = await invoke_with_delivery(
                    agent.propose_tools(messages, tools),
                    delivery, messages, managed=managed, native=True,
                )
                pending_tool_deliveries = []
                pending_hints = []
                calls_in_response = tool_calls(assistant)
                messages.append(assistant)
                exposed = exposed_tools(tools)
                try:
                    parsed = [tool_arguments(
                        call, exposed,
                        audit=lambda data: audit("native_tool_arguments", {
                            "invocation": invocation, **data,
                        }),
                    ) for call in calls_in_response]
                    updates = [index for index, (name, _) in enumerate(parsed)
                               if name == "submit_discovery_update"]
                    endings = sum(name == "return_result" for name, _ in parsed)
                    actions = len(parsed) - len(updates) - endings
                    if len(updates) > 1 or endings > 1 or actions > 4 or (endings and actions):
                        raise tool_failure(
                            "SCOPING_BATCH_CONFLICT", "tool_calls",
                            "Use one discovery update and up to four independent actions, "
                            "or one end decision with an optional update.",
                        )
                    for name, arguments in parsed:
                        try:
                            action = scoping_native_action(
                                name, arguments, availability, check_authority=False,
                            )
                            if (
                                name == "inspect_evidence" and isinstance(action, ScopingInspectEvidence)
                                and reference_snapshot is not None
                                and access is not None
                            ):
                                request = action.request.root
                                refs = tuple(getattr(request, "observation_ids", ()))
                                if isinstance(request, InspectMaterialAction):
                                    refs += (request.ref,)
                                raw_only = request.operation in {"search", "read", "select_structure"}
                                if (access.allow_text or not raw_only) and any(
                                    ref not in reference_snapshot for ref in refs
                                ):
                                    raise tool_failure(
                                        "SCOPING_MATERIAL_NOT_AVAILABLE", "request",
                                        "Use material already available before this response.",
                                    )
                                if access and not access.knows_cursor(EvidenceAction(request)):
                                    raise tool_failure(
                                        "EVIDENCE_CURSOR_MISMATCH", "request.cursor",
                                        "Use a cursor from a previous response.",
                                    )
                        except ValidationError as exc:
                            schema = next(
                                tool["function"]["parameters"] for tool in tools
                                if tool["function"]["name"] == name
                            )
                            raise argument_failure(exc, schema) from None
                        except ValueError as exc:
                            raise tool_failure("TOOL_NOT_ADMITTED", "$", str(exc)) from None
                except ModelCallFailed as exc:
                    messages[-1:] = rejected_exchange(
                        "Previous Scoping actions.", assistant, calls_in_response, exc,
                    )[1:]
                    feedback = error_result(exc)
                    audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": feedback})
                    for call in calls_in_response:
                        audit("scoping_tool_result", {
                            "invocation": invocation, "tool_call_id": call["id"],
                            "status": "REJECTED", "code": exc.code,
                        })
                    no_progress += 1
                    if closing_turns >= MAX_CLOSING_TURNS or (
                        no_progress >= max_no_progress and not closing_available()
                    ):
                        return None, "SCOPING_INVALID_MODEL_OUTPUT", calls
                    continue
        except TimeoutError:
            return None, "SCOPING_DEADLINE", calls
        except BudgetExceeded:
            return None, "SCOPING_MODEL_BUDGET", calls
        except ModelCallFailed as exc:
            if str(exc) == "LLM_CASE_DEADLINE":
                return None, "SCOPING_DEADLINE", calls
            if not str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                return None, exc.code, calls
            # The request may have reached the model even if its response was malformed.
            # Never replay sensitive tool content on a subsequent request.
            for message in messages:
                if message.get("role") == "tool":
                    message["content"] = dumps({"status": "CONTENT_CLEARED_AFTER_INVALID_RESPONSE"})
            pending_tool_deliveries = []
            pending_hints = []
            if access:
                access.discard_feedback()
            feedback = _scoping_issue(
                "SCOPING_INVALID_MODEL_OUTPUT",
                reason=str(exc),
                detail=list(exc.detail) if exc.detail else [],
            )
            audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": feedback})
            no_progress += 1
            if closing_turns >= MAX_CLOSING_TURNS or (
                no_progress >= max_no_progress and not closing_available()
            ):
                return None, "SCOPING_INVALID_MODEL_OUTPUT", calls
            continue
        new_observations = cognitive_changes = 0
        batch_progress = False
        hard_stop = None
        update_issue = None
        correction_needed = False
        order = updates + [index for index in range(len(parsed)) if index not in updates]
        for index in order:
            tool_call = calls_in_response[index]
            name, arguments = parsed[index]
            tool_id = tool_call["id"]
            if hard_stop is None:
                try:
                    if seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    check_retry()
                except (ContractViolation, PermissionDenied, BudgetExceeded) as exc:
                    hard_stop = str(exc)
            if hard_stop or (name == "return_result" and (correction_needed or update_issue)):
                code = hard_stop or "DISCOVERY_CORRECTION_REQUIRED"
                messages.append(tool_result(tool_id, {"status": "REJECTED", "code": code}))
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id,
                    "status": "REJECTED", "code": code,
                })
                continue
            operations = (
                current_read_operations() if current_read_operations is not None
                else context.authorized_investigation.get("network_read_operations_by_device", {})
            )
            reads_left = reads_available()
            accesses_left = min(
                access.available(BudgetResource.EVIDENCE_ACCESS) if access else 0,
                max(0, max_accesses - accesses),
            )
            availability = ScopingToolAvailability(
                historical_available=goal.mode != "INITIAL_SCOPE",
                device_operations={name: frozenset(op for op in ops if op != "READ_CLI")
                                   for name, ops in operations.items() if ops},
                network_reads_available=True,
                discovery_available=submit is not None,
                cli_available=any("READ_CLI" in ops for ops in operations.values()),
                cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                evidence_available=access is not None, skills_available=True,
                relations_available=bool(access and getattr(access, "relations", None) is not None),
            )
            progress = False
            feedback = None
            evidence_feedback = None
            auto_state = None
            observation_id = None
            try:
                turn = scoping_native_action(name, arguments, availability)
            except (ValidationError, ValueError) as exc:
                schema = next(tool["function"]["parameters"] for tool in tools
                              if tool["function"]["name"] == name)
                failure = (
                    exc if isinstance(exc, ModelCallFailed)
                    else argument_failure(exc, schema) if isinstance(exc, ValidationError)
                    else tool_failure("TOOL_NOT_ADMITTED", "$", "Check current Scoping permissions.",
                                      stage="HOST_ADMISSION")
                )
                feedback = _scoping_issue(failure.code, reason=str(failure), detail=list(failure.detail))
                messages.append(tool_result(tool_id, error_result(failure, tool=name)))
                audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": feedback})
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id,
                    "status": "REJECTED", "code": failure.code,
                })
                continue
            action = turn.kind
            raw_room = access.raw_turn_capacity() if access else None
            unavailable_resource = None
            if action in {"READ_CLI", "READ_NETWORK"} and reads_left <= 0:
                unavailable_resource = BudgetResource.NETWORK_READ
            elif action == "INSPECT_EVIDENCE" and accesses_left <= 0:
                unavailable_resource = BudgetResource.EVIDENCE_ACCESS
            elif raw_room == 0 and access and access.allow_text and (
                action == "READ_CLI" or (
                    isinstance(turn, ScopingInspectEvidence)
                    and turn.request.operation in {"read", "search", "select_structure"}
                ) or (
                    action == "READ_NETWORK" and access.available(BudgetResource.MODEL_RAW_BYTES) == 0
                )
            ):
                unavailable_resource = BudgetResource.MODEL_RAW_BYTES
            if unavailable_resource is not None:
                feedback = skip_budget(invocation, tool_id, unavailable_resource)
                continue
            if action == "SUBMIT_DISCOVERY_UPDATE":
                assert submit is not None
                try:
                    receipt = submit(turn, retrieved)
                except ReferenceIssue as exc:
                    feedback = {"stage": "HOST_ADMISSION", **exc.feedback()}
                    if exc.code == "DISCOVERY_SOURCE_QUOTE_REQUIRED":
                        feedback["example"] = {"source": exc.ref, "quote": "<exact text already delivered>"}
                    update_issue = feedback
                except (ContractViolation, PermissionDenied, BudgetExceeded, ValidationError, SQLiteError) as exc:
                    reason = str(exc) if isinstance(exc, ContractViolation) else "DISCOVERY_COMMIT_REJECTED"
                    code, _, path = reason.partition(" at ")
                    if not path:
                        code, _, path = reason.partition(": ")
                    path = path.partition(": ")[0]
                    feedback = _scoping_issue(
                        code, reason=reason, **({"field_path": path} if path else {})
                    )
                    if code == "DISCOVERY_NEED_REQUIRES_USER_INTENT":
                        feedback["next_step"] = "Use the case task constraints for authorization. Keep unresolved user intent open."
                    update_issue = feedback
                else:
                    progress = receipt["status"] == "COMMITTED"
                    cognitive_changes = sum(
                        len(rows) for key in ("committed_refs", "new_need_refs")
                        if isinstance(rows := receipt.get(key), list)
                    )
                    progress |= bool(cognitive_changes)
                    correction_needed = receipt["status"] in {"PARTIAL", "NEEDS_CORRECTION"}
                    if correction_needed:
                        feedback = _scoping_issue("DISCOVERY_CORRECTION_REQUIRED")
                    messages.append(tool_result(tool_id, receipt))
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id, "status": receipt["status"],
                    })
                    batch_progress |= progress
                    continue
            elif action == "RETURN_RESULT":
                messages.append(tool_result(tool_id, {"status": "ACCEPTED"}))
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id, "status": "ACCEPTED",
                })
                audit("scoping_turn", {"round": calls, "action": action, "status": "ACCEPTED"})
                return turn, "RETURN_RESULT", calls
            elif isinstance(turn, ScopingInspectEvidence):
                if access is None:
                    feedback = _scoping_issue("EVIDENCE_ACCESS_UNAVAILABLE")
                elif accesses_left <= 0:
                    feedback = _scoping_issue("SCOPING_EVIDENCE_ACCESS_LIMIT")
                else:
                    accesses += 1
                    progress = access.execute(
                        EvidenceAction(turn.request.root), tool_call=(invocation, tool_id),
                        raw_capacity=raw_room,
                    )
                    rejection = access.rejection_code
                    feedback = None if rejection is None else _scoping_issue(rejection)
                    state = access.detach_feedback()
                    if rejection and (resource := _EVIDENCE_BUDGET_ERRORS.get(rejection)):
                        feedback = skip_budget(invocation, tool_id, resource)
                        continue
                    if state is not None:
                        evidence_feedback = agent.project_payload(state[0])
                        if isinstance(evidence_feedback, dict):
                            auto_state = (evidence_feedback, *state[1:])
            elif action == "LOAD_SKILL":
                proposal = SkillLoadProposal.model_validate(turn.model_dump(exclude={"kind"}))
                progress, feedback = load_skill(proposal)
                if isinstance(feedback, str):
                    feedback = _scoping_issue(feedback)
            else:
                proposal_type = CliReadProposal if action == "READ_CLI" else DiagnosisReadProposal
                proposal = proposal_type.model_validate(turn.model_dump(exclude={"kind"}))
                if proposal.device.upper() not in devices:
                    feedback = _scoping_issue("SCOPING_READ_OUTSIDE_BOUNDARY")
                else:
                    try:
                        async with timeout(max(0, seconds())):
                            read_result = await read(proposal, reads_left > 0)
                            progress, feedback = read_result[:2]
                            observation_id = read_result[2] if len(read_result) > 2 else None
                    except TimeoutError:
                        hard_stop = "SCOPING_DEADLINE"
                        feedback = _scoping_issue(hard_stop)
                    except (ContractViolation, PermissionDenied, BudgetExceeded, SQLiteError) as exc:
                        if isinstance(exc, SQLiteError):
                            code = "SCOPING_READ_COMMIT_FAILED"
                            hard_stop = code
                        else:
                            code = str(exc).partition(":")[0]
                        feedback = _scoping_issue(code)
                    if _issue_code(feedback) == "RAW_OUTPUT_ARCHIVE_FAILED":
                        hard_stop = "RAW_OUTPUT_ARCHIVE_FAILED"
                    if progress and observation_id:
                        new_observations += 1
                    evidence_feedback = None
                    if feedback is None and access is not None and observation_id:
                        hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                        if hint is not None:
                            evidence_feedback = {"status": "AVAILABLE", "archive": hint}
                            if raw_room and accesses_left > 0:
                                archived_size = hint["captured_bytes"]
                                assert isinstance(archived_size, int)
                                size = min(archived_size, MAX_WINDOW_BYTES)
                                accesses += 1
                                request = EvidenceAction.model_validate({
                                    "operation": "read", "observation_ids": [observation_id],
                                    "stream": "stdout", "byte_range": [0, size],
                                })
                                access.execute(
                                    request, raw_capacity=raw_room,
                                )
                                state = access.detach_feedback()
                                if state is not None:
                                    evidence_feedback = agent.project_payload({
                                        **state[0], "archive": hint,
                                        "_projection_source": "TOOL_RESULT" if progress else "ACCESS",
                                    })
                                    if isinstance(evidence_feedback, dict):
                                        auto_state = (evidence_feedback, *state[1:])
                            else:
                                resource = (
                                    BudgetResource.EVIDENCE_ACCESS if accesses_left <= 0
                                    else BudgetResource.MODEL_RAW_BYTES
                                )
                                evidence_feedback.update(
                                    code="SKIPPED_BUDGET_EXHAUSTED", resource=resource.value,
                                )
            message = {
                "role": "tool", "tool_call_id": tool_id,
                "content": dumps(agent.project_payload({"status": "rejected" if feedback else "executed",
                                  "feedback": feedback, "progress": progress,
                                  **({"evidence_access_feedback": evidence_feedback}
                                     if evidence_feedback is not None and auto_state is None else {})}), ensure_ascii=False),
            }
            messages.append(message)
            if auto_state is not None:
                pending_tool_deliveries.append((message, auto_state))
            elif evidence_feedback is not None and observation_id:
                pending_hints.append((message, observation_id))
            audit("scoping_turn", {
                "round": calls, "action": action, "status": "REJECTED" if feedback else "EXECUTED",
                "reason": feedback, "progress": progress,
            })
            audit("scoping_tool_result", {
                "invocation": invocation, "tool_call_id": tool_id,
                "status": "REJECTED" if feedback else "EXECUTED", "code": _issue_code(feedback),
            })
            batch_progress |= progress
        feedback = update_issue or feedback
        if hard_stop:
            return None, hard_stop, calls
        progress_snapshot = {
            "new_observations": new_observations,
            "committed_discoveries_and_needs": cognitive_changes,
        }
        rounds_without_discovery = 0 if cognitive_changes else rounds_without_discovery + 1
        progress_snapshot["rounds_without_discovery"] = rounds_without_discovery
        if update_issue:
            progress_snapshot["guidance"] = (
                "Correct the first rejected field. Commit a small source-backed discovery before expanding it. "
                "Use the current task constraints for read and attribution authority."
            )
        elif new_observations or (batch_progress and not cognitive_changes):
            progress_snapshot["guidance"] = (
                "Commit findings from the delivered evidence in your next response. "
                "You can also request an independent read. Prefer unread_ranges for remaining gaps."
            )
        if access:
            progress_snapshot["remaining_evidence_resources"] = access.remaining()
        no_progress = 0 if batch_progress else no_progress + 1
        if closing_turns >= MAX_CLOSING_TURNS:
            return None, "SCOPING_CLOSING_LIMIT", calls
        # A quiet batch can consume the last raw bytes while sending its request.
        # Keep the first closing turn and one correction within the existing call limit.
        if closing_turns == 0 and (correction_needed or update_issue) and no_progress >= max_no_progress:
            repair_only = True
        if no_progress >= max_no_progress and not closing_available():
            return None, _issue_code(feedback) or "SCOPING_NO_PROGRESS", calls
    return None, "SCOPING_MODEL_TURN_LIMIT", calls


def build_scoping_result(
    *,
    delegation_id: str,
    goal: ScopingGoal,
    returned: ScopingReturnResult | None,
    stop_reason: str,
    model_calls: int,
    case_revision: int,
    scope_revision: int,
    network_revision: int,
    new_relations: tuple[NetworkRelation, ...],
    observation_operations: dict[str, str],
    active_evidence_ids: frozenset[str],
    new_evidence: tuple[str, ...],
    new_spans: tuple[str, ...],
    budget_used: dict[str, int],
    allow_raw: bool,
    local_access_available: bool,
    usable_observation_refs: frozenset[str] = frozenset(),
    read_limitations: tuple[str, ...] = (),
    discoveries: tuple[DiscoveryRecord, ...] = (),
    unresolved_need_refs: tuple[str, ...] = (),
) -> ScopingResult:
    relations = new_relations
    visible_relations = relations[:RESULT_RELATION_LIMIT]
    known = {object_fingerprint(obj) for obj in goal.known_objects}
    objects = {
        object_fingerprint(obj): obj
        for obj in (
            *(obj for row in visible_relations for obj in (row.source_object, row.target_object)),
            *(obj for row in discoveries if row.kind == "OBJECT" for obj in row.objects),
        )
        if object_fingerprint(obj) not in known
    }
    sources = {source.ref: source for row in discoveries for source in row.sources}
    spans = tuple(dict.fromkeys((*new_spans, *(ref for ref in sources if ref.startswith("span:")))))
    evidence = tuple(dict.fromkeys((
        *(ref for ref in sources if ref in active_evidence_ids),
        *(ref for row in visible_relations for ref in row.source_refs if ref in active_evidence_ids),
        *new_evidence,
    )))
    observations = tuple(dict.fromkeys((
        *observation_operations, *(ref for source in sources.values() for ref in source.observation_refs),
    )))
    usable_observation = bool(usable_observation_refs.intersection(observations))
    material = bool(discoveries or visible_relations or evidence or spans or usable_observation)
    anchors = {obj.identity.get("device") for obj in goal.known_objects}
    relevant_relation = any(
        endpoint.identity.get("device") in anchors
        for row in visible_relations for endpoint in (row.source_object, row.target_object)
    )
    answered = (
        returned is not None and returned.sufficiency == "SUFFICIENT"
        and bool(discoveries or evidence or spans or usable_observation or relevant_relation)
        and not returned.unresolved and not unresolved_need_refs
    )
    unresolved = returned.unresolved if returned is not None else goal.structural_unknowns
    return ScopingResult(
        delegation_id=delegation_id, goal=goal,
        outcome=(
            "ANSWERED" if answered
            else "PARTIAL" if material
            else "BLOCKED"
        ),
        stop_reason=stop_reason, case_revision=case_revision,
        scope_revision=scope_revision, network_revision=network_revision,
        model_calls=model_calls,
        physical_reads=budget_used.get(BudgetResource.NETWORK_READ.value, 0),
        evidence_accesses=budget_used.get(BudgetResource.EVIDENCE_ACCESS.value, 0),
        budget_used=budget_used,
        observation_refs=observations, evidence_refs=evidence, span_refs=spans, relations=visible_relations,
        summary=returned.summary if returned else None,
        discovery_refs=tuple(row.ref for row in discoveries),
        unresolved_need_refs=unresolved_need_refs,
        agent_sufficiency=returned.sufficiency if returned else None,
        discovered_objects=tuple(objects.values()),
        omitted_relations=len(relations) - len(visible_relations),
        unresolved=unresolved,
        limitations=tuple(dict.fromkeys((
            *(returned.limitations if returned else ()),
            *((stop_reason,) if returned is None else ()),
            *read_limitations,
            *(("MODEL_RAW_OUTPUT_NOT_AUTHORIZED",) if not allow_raw else ()),
            *(("EVIDENCE_ACCESS_UNAVAILABLE",) if not local_access_available else ()),
            *(("LLDP_REPORTS_LOCAL_ADJACENCY_ONLY",)
              if READ_LLDP_NEIGHBORS in observation_operations.values() else ()),
        ))),
    )
