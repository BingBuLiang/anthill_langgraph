"""Host admission and bounded dispatch for the existing Scoping Agent."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from json import dumps, loads
from math import isfinite
from sqlite3 import Error as SQLiteError

from pydantic import JsonValue, ValidationError

from anthill.case.evidence_access import EvidenceAccess
from anthill.case.references import ReferenceIssue
from anthill.contracts.case import TaskContract
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource, ObjectType
from anthill.contracts.errors import BudgetExceeded, ContractViolation, PermissionDenied
from anthill.contracts.evidence_access import EvidenceAction, InspectMaterialAction
from anthill.contracts.paths import PathGoal, PathKind
from anthill.contracts.scoping import (
    ScopingTopologyUpdate,
    ScopingGoal,
    ScopingInspectEvidence,
    ScopingResult,
    ScopingReturnResult,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    argument_failure,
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
    SCOPING_WRITE_TOOLS,
    ScopingToolAvailability,
    scoping_native_action,
    scoping_native_tools,
)
from anthill.knowledge.skills import SkillSessionState
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT


SCOPING_ROLE = "diagnosis.scoping"
MAX_NO_PROGRESS = 2
RESULT_RELATION_LIMIT = 16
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
class ScopingLimits:
    max_reads: int = 12
    max_calls: int = 18
    max_accesses: int = 24
    max_raw_bytes: int = 64 * 1024
    seconds: float = 180
    case_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 3),
        (BudgetResource.NETWORK_READ, 2),
        (BudgetResource.EVIDENCE_ACCESS, 16),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 16 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 32 * 1024),
    )
    parent_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 1),
        (BudgetResource.EVIDENCE_ACCESS, 1),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 2 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 4 * 1024),
    )
    working_set_bytes: int | None = None

    def __post_init__(self) -> None:
        if min(self.max_reads, self.max_calls, self.max_accesses, self.max_raw_bytes) < 0:
            raise ValueError("Scoping limits must be nonnegative")
        if self.working_set_bytes is not None and (
            type(self.working_set_bytes) is not int or self.working_set_bytes <= 0
        ):
            raise ValueError("Scoping working_set_bytes must be a positive integer")
        if not isfinite(self.seconds) or self.seconds <= 0:
            raise ValueError("Scoping needs a positive time limit")
        for reserve in (self.case_reserve, self.parent_reserve):
            if len(dict(reserve)) != len(reserve) or any(amount < 0 for _, amount in reserve):
                raise ValueError("Scoping reserves must be unique and nonnegative")


DELEGATED_SCOPING_LIMITS = ScopingLimits(
    max_reads=4, max_calls=12, max_accesses=12, seconds=60,
    case_reserve=((BudgetResource.LLM_CALL, 1),),
)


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


_FINAL_INTERACTION = (
    "Investigation has ended. Call return_result once using committed, currently visible knowledge. "
    "Report gaps and limitations. No changes can be saved on this interaction."
)
_RECORDED_ACTIONS = SCOPING_WRITE_TOOLS | {
    "read_network", "read_cli", "inspect_evidence", "query_topology", "load_skill", "return_result",
}
_RECORDED_ERRORS = {
    "TOPOLOGY_SOURCE_SCOPE_MISMATCH", "TOPOLOGY_SOURCE_UNAVAILABLE", "TOPOLOGY_SOURCE_REQUIRED",
    "TOPOLOGY_REF_UNAVAILABLE", "TOPOLOGY_ENDPOINT_INVALID", "INVALID_TOOL_ARGUMENTS", "SCOPING_BATCH_CONFLICT",
}


def _summarize_exchange(exchange: list[dict]) -> list[dict]:
    if not exchange:
        return []
    names = {
        call["id"]: call["function"]["name"] for call in exchange[0].get("tool_calls", ())
        if call["function"]["name"] in _RECORDED_ACTIONS
    }
    summary = []
    for message in exchange[1:]:
        if message["role"] != "tool" or (name := names.get(message["tool_call_id"])) is None:
            continue
        content = loads(message["content"])
        status = str(content.get("status")).upper()
        if status not in {"COMMITTED", "NO_CHANGE", "EXECUTED", "REJECTED", "SKIPPED"}:
            continue
        code = content.get("code") or _issue_code(content.get("feedback"))
        summary.append({
            "tool": name, "status": status,
            **({"code": code} if isinstance(code, str) and code in _RECORDED_ERRORS else {}),
            **({"knowledge_committed": status == "COMMITTED"} if name in SCOPING_WRITE_TOOLS else {}),
        })
    return summary if len(dumps(summary).encode()) <= 2048 else []


def _write_rejected(feedback: dict, tool: str, *, delegated: bool) -> None:
    prefix = {"record_lead": "leads[0]", "record_unknown": "context_need_updates[0]"}.get(tool)
    path = feedback.get("field_path")
    if prefix and isinstance(path, str) and (path == prefix or path.startswith(f"{prefix}.")):
        visible_path = path.removeprefix(prefix).removeprefix(".") or "$"
        feedback["field_path"] = visible_path
        if isinstance(reason := feedback.get("reason"), str):
            feedback["reason"] = reason.replace(f" at {path}", f" at {visible_path}", 1)
    next_actions = "Correct this item if useful, or continue with committed knowledge."
    if tool == "submit_topology_update":
        if feedback.get("code") in {"TOPOLOGY_ENDPOINT_INVALID", "TOPOLOGY_NODE_REQUIRED", "TOPOLOGY_REF_UNAVAILABLE"}:
            next_actions = ("Use topology node IDs or same-update object aliases. Match the source and "
                            "target types in the selected relation's signature. ")
        else:
            next_actions = ("For a needed graph change, cite a delivered fact ID, stdout source_ref "
                            "or retained span for the relevant device and assertion. ")
        if delegated:
            next_actions += ("Use record_lead for an independent sourced comparison, "
                             "record_unknown for an open question, or return_result with "
                             "committed knowledge.")
        else:
            next_actions += ("Use return_result to hand off comparisons in summary, open questions "
                             "in unresolved, and coverage limits in limitations.")
    feedback.update(status="REJECTED", knowledge_committed=False, next_actions=next_actions)


async def investigate_structure(
    *,
    agent: ModelScopingAgent,
    delegation_id: str,
    goal: ScopingGoal,
    pack: Callable[[], ContextPack],
    project: Callable[[ContextPack], dict],
    read: Callable[[DiagnosisReadProposal | CliReadProposal, bool], Awaitable[
        tuple[bool, JsonValue | None] | tuple[bool, JsonValue | None, str]
        | tuple[bool, None, str, dict[str, JsonValue]]
    ]],
    load_skill: Callable[[SkillLoadProposal], tuple[bool, str | None]],
    access: EvidenceAccess | None,
    submit: Callable[[ScopingTopologyUpdate, Collection[str]], dict[str, JsonValue]] | None = None,
    evidence_delivered: Callable[[Collection[str]], None] = lambda _: None,
    available: Callable[[BudgetResource], int],
    seconds: Callable[[], float],
    audit: Callable[[str, dict[str, JsonValue]], None],
    check_retry: Callable[[], None] = lambda: None,
    charge_model_call: Callable[[], None] | None = None,
    current_read_operations: Callable[[], dict[str, list[str]]] | None = None,
    material_refs: Callable[[], Collection[str]] | None = None,
    topology_delivered: Callable[[Collection[str]], None] = lambda _: None,
    semantic_state: Callable[[], object] = lambda: None,
    material_identity: Callable[[str], object] = lambda ref: ref,
) -> tuple[ScopingReturnResult | None, str, int]:
    """Execute one serial assignment against the remaining global budget."""
    delegated = goal.mode != "INITIAL_SCOPE"
    no_progress = calls = 0
    messages: list[dict] = []
    retrieved: set[str] = set()
    confirmed_material: set[tuple] = set()
    confirmed_knowledge: set[str] = set()
    confirmed_coverage: dict[tuple, list[list[int]]] = {}
    coverage_changes = 0
    pending_tool_deliveries = []
    pending_hints = []
    correction = None
    earlier_actions = []
    committed_knowledge = False

    def remaining_resources() -> dict:
        return {
            resource.value: available(resource)
            for resource in (BudgetResource.LLM_CALL, BudgetResource.NETWORK_READ,
                             BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES,
                             BudgetResource.MODEL_RAW_BYTES)
        } | {"seconds": max(0, seconds())}

    def skip_budget(invocation: str, tool_id: str, resource: BudgetResource) -> dict[str, JsonValue]:
        code = "SKIPPED_BUDGET_EXHAUSTED"
        skipped = {"status": "SKIPPED", "code": code, "resource": resource.value}
        messages.append(tool_result(tool_id, skipped))
        audit("scoping_tool_result", {"invocation": invocation, "tool_call_id": tool_id, **skipped})
        return _scoping_issue(code, resource=resource.value)

    while True:
        if seconds() <= 0:
            return None, "SCOPING_DEADLINE", calls
        remaining = available(BudgetResource.LLM_CALL)
        if remaining <= 0:
            return None, "SCOPING_MODEL_BUDGET", calls
        if no_progress >= MAX_NO_PROGRESS and not (
            pending_tool_deliveries or confirmed_material or confirmed_coverage or committed_knowledge
        ):
            return None, "SCOPING_NO_PROGRESS", calls
        terminal = remaining == 1 or no_progress >= MAX_NO_PROGRESS
        try:
            check_retry()
        except (ContractViolation, PermissionDenied, BudgetExceeded) as exc:
            return None, str(exc), calls

        context = pack()
        reference_snapshot = frozenset(material_refs()) if material_refs is not None else None
        cursor_snapshot = access.cursor_refs() if access is not None else frozenset()
        accesses_left = available(BudgetResource.EVIDENCE_ACCESS) if access else 0
        material_count = len(confirmed_material)
        coverage_before = coverage_changes
        knowledge_count = len(confirmed_knowledge)
        state_before = semantic_state()
        calls += 1
        audit("scoping_input", {
            "round": calls,
            "invocation_id": f"{delegation_id}:{calls}",
            "scope_revision": context.investigation_scope.revision,
            "observation_refs": [row.observation_id for row in context.observation_summary],
            "evidence_refs": [row.evidence_id for row in context.evidence_summary],
            "span_refs": [row.span_id for row in context.retained_spans],
            "topology_refs": [row.id for row in (*context.topology.nodes, *context.topology.edges)],
            "lead_refs": [row.id for row in context.leads],
        })
        calls_in_response = []
        batch_issue = None
        try:
            async with timeout(max(0, seconds())):
                payload = {
                    "mode": goal.mode,
                    "scoping_goal": goal.model_dump(
                        mode="json", exclude_defaults=True,
                        exclude={"hypothesis_refs", "mode", "boundary_devices"},
                    ),
                    "context_pack": project(context),
                    "remaining_resources": remaining_resources(),
                }
                if terminal:
                    payload["final_instruction"] = _FINAL_INTERACTION
                if earlier_actions:
                    payload["earlier_actions"] = earlier_actions
                knowledge_refs = {
                    (item.skill_id, item.section_id, item.content_digest):
                    SkillSessionState.canonical_ref(item)
                    for item in context.knowledge_slices
                }
                projected_context = payload["context_pack"]
                if projected_context.get("knowledge_slices"):
                    for item in projected_context["knowledge_slices"]:
                        item.pop("referenced_by_hypotheses", None)
                if correction is not None:
                    payload["protocol_feedback"] = correction
                correction = None
                operations = context.authorized_investigation.get("network_read_operations_by_device", {})
                device_operations = {
                    name: frozenset(op for op in ops if op != "READ_CLI")
                    for name, ops in operations.items() if ops
                }
                availability = ScopingToolAvailability(
                    device_operations=device_operations,
                    delegated=delegated,
                    network_reads_available=True,
                    topology_update_available=submit is not None,
                    cli_available=any("READ_CLI" in ops for ops in operations.values()),
                    cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                    evidence_available=accesses_left > 0,
                    relations_available=(
                        accesses_left > 0 and getattr(access, "relations", None) is not None
                    ),
                    skills_available=True,
                )
                terminal_availability = replace(
                    availability, network_reads_available=False, topology_update_available=False,
                    evidence_available=False, skills_available=False, relations_available=False,
                )
                # Preserve the complete latest tool exchange, including parallel calls.
                last_assistant = next(
                    (index for index in range(len(messages) - 1, -1, -1)
                     if messages[index].get("role") == "assistant"),
                    None,
                )
                messages = messages[last_assistant:] if last_assistant is not None else []
                earlier_actions = _summarize_exchange(messages)
                messages.append({"role": "user", "content": dumps(agent.project_payload(payload), ensure_ascii=False)})
                invocation = f"{delegation_id}:{calls}"

                def prepare(wire: object, fits: Callable[[object], bool]) -> object:
                    assert isinstance(wire, list)
                    try:
                        check_retry()
                    except ContractViolation as exc:
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED") from exc
                    projected = [dict(message) for message in wire]
                    by_call = {message["tool_call_id"]: message for message in projected
                               if message["role"] == "tool"}
                    entries = []

                    for tool_id, state in pending_tool_deliveries:
                        checked = (
                            {"status": "NOT_DELIVERED_AT_HANDOFF"}
                            if terminal and state[0].get("operation") != "query_topology" else
                            access.revalidate_detached(state, f"{delivery.invocation}:{tool_id}")[0]
                        )
                        if checked.get("windows"):
                            checked = {**checked, "windows": [
                                {**window, "tool_call_id": tool_id} for window in checked["windows"]
                            ]}
                        message = by_call[tool_id]
                        content = loads(message["content"])
                        content["evidence_access_feedback"] = checked
                        entries.append((message, content, checked))
                    for message, observation_id in pending_hints:
                        sent = by_call[message["tool_call_id"]]
                        content = loads(sent["content"])
                        hint = None if terminal else access.archived_stdout_hint(observation_id, include_incomplete=True)
                        content["evidence_access_feedback"] = (
                            {**content["evidence_access_feedback"], "archive": hint} if hint else
                            {"status": "NOT_DELIVERED_AT_HANDOFF"} if terminal else
                            {"status": "REJECTED", "code": "EVIDENCE_NOT_AUTHORIZED"}
                        )
                        sent["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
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

                    if not fits(encode([])):
                        current.pop("earlier_actions", None)
                    if not fits(encode([])):
                        slices = current["context_pack"].get("knowledge_slices", [])
                        while slices and not fits(encode([])):
                            slices.pop(0)  # Skill sessions project in LRU order.
                    if access is None:
                        return encode([])
                    windows = access.select_working_set(
                        [result for _, _, result in entries],
                        fits=lambda windows: fits(encode(windows)), terminal=terminal,
                    )
                    return encode(windows)

                def dispatch(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    if terminal:
                        audit("scoping_return_only_dispatched", {
                            "invocation": invocation, "round": calls,
                            "trigger": "MODEL_BUDGET" if no_progress < MAX_NO_PROGRESS else "NO_PROGRESS",
                        })
                    if access:
                        access.dispatch_working_set(
                            invocation, current.get("evidence_working_set", []),
                            feedbacks=[row for row in (
                                *(result.get("evidence_access_feedback") for result in tool_results),
                            ) if isinstance(row, dict)],
                        )

                def confirm(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    nonlocal coverage_changes
                    wire = current.get("context_pack", {})
                    batch = [row["evidence_access_feedback"] for row in tool_results
                             if isinstance(row.get("evidence_access_feedback"), dict)]
                    if access:
                        refs = access.confirm_working_set(
                            invocation, current.get("evidence_working_set", []), fold_idle=True,
                        )
                        for ref in refs:
                            receipt = access.confirmed_stdout_receipt(ref)
                            if receipt is not None:
                                key = (
                                    material_identity(receipt.observation_id), receipt.stream,
                                    receipt.blob_digest,
                                )
                                previous = confirmed_coverage.get(key, [])
                                ranges = [(start, end) for start, end in previous]
                                ranges.append((receipt.start, receipt.end))
                                merged = EvidenceAccess.merge_ranges(ranges)
                                if merged != previous:
                                    confirmed_coverage[key] = merged
                                    coverage_changes += 1
                        for row in batch:
                            access.delivered(row, invocation)
                    sent_evidence = {row["evidence_id"]: row["fact"] for row in wire.get("evidence_summary", [])
                                     if row.get("fact")}
                    retrieved.update(
                        row.evidence_id for row in context.evidence_summary
                        if row.evidence_id in sent_evidence
                        and row.active and row.epoch_match is EpochMatch.MATCH
                        and row.fact.get("kind") != "raw_cli"
                        and (row.fact.get("kind") != VRP_TOPOLOGY_FACT
                             or sent_evidence[row.evidence_id] == row.fact)
                    )
                    for sent in batch:
                        normalized = sent.get("normalized_evidence")
                        if (
                            isinstance(normalized, dict) and normalized.get("fact")
                            and normalized["fact"].get("kind") != "raw_cli"
                            and sent.get("active") is True and sent.get("epoch_match") == "MATCH"
                            and (normalized["fact"].get("kind") != VRP_TOPOLOGY_FACT or access is not None
                                 and access.confirmed_topology_fact(normalized["evidence_id"], normalized["fact"]))
                        ):
                            retrieved.add(normalized["evidence_id"])
                    for ref in retrieved:
                        confirmed_material.add(("fact", material_identity(ref)))
                    evidence_delivered(retrieved)
                    topology_refs = {
                        item["id"] for group in ("nodes", "edges")
                        for item in wire.get("topology", {}).get(group, ()) if "id" in item
                    }
                    for item in batch:
                        for group in ("nodes", "edges"):
                            topology_refs.update(
                                row["id"] for row in item.get(group, ()) if "id" in row
                            )
                        for key in ("node", "edge"):
                            row = item.get(key)
                            if isinstance(row, dict) and "id" in row:
                                topology_refs.add(row["id"])
                    topology_delivered(topology_refs)
                    sent_knowledge = {
                        knowledge_refs[key] for item in wire.get("knowledge_slices", ())
                        if (key := (item["skill_id"], item["section_id"], item["content_digest"]))
                        in knowledge_refs
                    }
                    new_knowledge = sent_knowledge - confirmed_knowledge
                    if new_knowledge:
                        confirmed_knowledge.update(new_knowledge)
                        audit("scoping_knowledge_delivered", {
                            "invocation": invocation,
                            "knowledge_refs": sorted(new_knowledge),
                        })

                def retry(wire: object, attempt: int) -> object:
                    nonlocal invocation, terminal
                    left = available(BudgetResource.LLM_CALL)
                    if left <= 0 or terminal or seconds() <= 0:
                        raise ModelCallFailed("SCOPING_MODEL_BUDGET")
                    try:
                        check_retry()
                    except (ContractViolation, PermissionDenied) as exc:
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED") from exc
                    latest = pack()
                    if any(getattr(latest, field) != getattr(context, field) for field in (
                        "task_constraints", "investigation_scope", "target_epochs",
                        "authorized_investigation", "observation_summary", "evidence_summary",
                        "retained_spans", "topology", "knowledge_slices",
                    )):
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED")
                    assert isinstance(wire, list)
                    invocation = f"{delegation_id}:{calls}:retry:{attempt}"
                    delivery.invocation = invocation
                    user_message = loads(wire[-1]["content"])
                    user_message["remaining_resources"] = remaining_resources()
                    if left == 1:
                        terminal = True
                        tools[:] = scoping_native_tools(terminal_availability)
                        user_message["final_instruction"] = _FINAL_INTERACTION
                    return [*wire[:-1], {**wire[-1], "content": dumps(user_message, ensure_ascii=False)}]

                delivery = ModelDelivery(
                    SCOPING_ROLE, invocation, confirm, retry=retry, max_retries=1,
                    charge=charge_model_call, prepare=prepare, on_dispatch=dispatch,
                )
                tools = scoping_native_tools(terminal_availability if terminal else availability)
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
                    names = tuple(call["function"]["name"] for call in calls_in_response)
                    endings = names.count("return_result")
                    updates = sum(name in SCOPING_WRITE_TOOLS for name in names)
                    actions = len(names) - updates - endings
                    if terminal and names != ("return_result",):
                        raise tool_failure(
                            "SCOPING_RETURN_ONLY", "tool_calls",
                            "Call return_result once with committed knowledge and remaining gaps.",
                        )
                    if updates > 1 or endings > 1 or actions > 4:
                        raise tool_failure(
                            "SCOPING_BATCH_CONFLICT", "tool_calls",
                            "Use one knowledge write and up to four independent actions, "
                            "or one end decision with an optional knowledge write.",
                        )
                except ModelCallFailed as exc:
                    messages[-1:] = rejected_exchange(
                        "Previous Scoping actions.", assistant, calls_in_response, exc,
                    )[1:]
                    batch_issue = error_result(exc)
                    if any(name in SCOPING_WRITE_TOOLS for name in names):
                        batch_issue["knowledge_committed"] = False
                    audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": batch_issue})
                    for call in calls_in_response:
                        audit("scoping_tool_result", {
                            "invocation": invocation, "tool_call_id": call["id"],
                            "status": "REJECTED", "code": exc.code,
                        })
                    calls_in_response = []
        except (TimeoutError, ContractViolation) as exc:
            code = str(exc).partition(":")[0]
            return None, (
                "SCOPING_DEADLINE" if isinstance(exc, TimeoutError) or code == "EVIDENCE_ACCESS_DEADLINE"
                else code
            ), calls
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
            batch_issue = _scoping_issue(
                "SCOPING_INVALID_MODEL_OUTPUT",
                reason=str(exc),
                detail=list(exc.detail) if exc.detail else [],
            )
            audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": batch_issue})
        hard_stop = None
        update_issue = None
        correction = batch_issue
        ending = any(call['function']['name'] == 'return_result' for call in calls_in_response)
        # Validate each action once against current authority. Updates precede the
        # end decision, while evidence reads are bound to the pre-response snapshot.
        for tool_call in sorted(
            calls_in_response, key=lambda call: (
                0 if call["function"]["name"] in SCOPING_WRITE_TOOLS
                else 2 if call["function"]["name"] == "return_result" else 1
            ),
        ):
            name = tool_call["function"]["name"]
            tool_id = tool_call["id"]
            if hard_stop is None:
                try:
                    if seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    check_retry()
                except (ContractViolation, PermissionDenied, BudgetExceeded) as exc:
                    hard_stop = str(exc)
            if hard_stop or (
                ending and name not in SCOPING_WRITE_TOOLS | {"return_result"}
            ):
                code = hard_stop or "SCOPING_RETURN_BATCH_ACTION_REJECTED"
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
            reads_left = available(BudgetResource.NETWORK_READ)
            accesses_left = available(BudgetResource.EVIDENCE_ACCESS) if access else 0
            availability = ScopingToolAvailability(
                device_operations={name: frozenset(op for op in ops if op != "READ_CLI")
                                   for name, ops in operations.items() if ops},
                delegated=delegated,
                network_reads_available=True,
                topology_update_available=submit is not None,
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
                _, arguments = tool_arguments(
                    tool_call, exposed, allow_trailing_comma=False,
                    audit=lambda data: audit("native_tool_arguments", {
                        "invocation": invocation, **data,
                    }),
                )
                turn = scoping_native_action(name, arguments, availability)
                if isinstance(turn, ScopingInspectEvidence):
                    request = turn.request.root
                    refs = tuple(getattr(request, "observation_ids", ()))
                    if isinstance(request, InspectMaterialAction):
                        refs += (request.ref,)
                    raw_only = request.operation in {"search", "read", "select_structure"}
                    if (
                        name == "inspect_evidence" and reference_snapshot is not None and access is not None
                        and (access.allow_text or not raw_only)
                        and any(ref not in reference_snapshot for ref in refs)
                    ):
                        raise tool_failure(
                            "SCOPING_MATERIAL_NOT_AVAILABLE", "request",
                            "Use material already available before this response.",
                        )
                    if (cursor := getattr(request, "cursor", None)) and cursor not in cursor_snapshot:
                        raise tool_failure(
                            "EVIDENCE_CURSOR_MISMATCH", "request.cursor",
                            "Use a cursor from a previous response.",
                        )
            except (ValidationError, ValueError) as exc:
                schema = next((tool["function"]["parameters"] for tool in tools
                               if tool["function"]["name"] == name), {})
                failure = (
                    exc if isinstance(exc, ModelCallFailed)
                    else argument_failure(exc, schema) if isinstance(exc, ValidationError)
                    else tool_failure("TOOL_NOT_ADMITTED", "$", "Check current Scoping permissions.",
                                      stage="HOST_ADMISSION")
                )
                feedback = error_result(failure, tool=name)
                if name in SCOPING_WRITE_TOOLS:
                    _write_rejected(feedback, name, delegated=delegated)
                    update_issue = feedback
                if failure.code == "TOOL_ARGUMENTS_TOO_LARGE":
                    # Retain the provider's call ID without replaying the rejected oversized arguments.
                    tool_call["function"] = {**tool_call["function"], "arguments": "{}"}
                messages.append(tool_result(tool_id, feedback))
                audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": feedback})
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id,
                    "status": "REJECTED", "code": failure.code,
                })
                continue
            action = turn.kind
            parser_updates = None
            raw_room = access.raw_turn_capacity() if access else None
            unavailable_resource = None
            if action == "INSPECT_EVIDENCE" and accesses_left <= 0:
                unavailable_resource = BudgetResource.EVIDENCE_ACCESS
            elif raw_room == 0 and access and access.allow_text and (
                isinstance(turn, ScopingInspectEvidence)
                and turn.request.operation in {"read", "search", "select_structure"}
            ):
                unavailable_resource = BudgetResource.MODEL_RAW_BYTES
            if unavailable_resource is not None:
                feedback = skip_budget(invocation, tool_id, unavailable_resource)
                continue
            if action == "SUBMIT_TOPOLOGY_UPDATE":
                assert submit is not None
                try:
                    receipt = submit(turn, retrieved)
                except ReferenceIssue as exc:
                    feedback = {"stage": "HOST_ADMISSION", **exc.feedback()}
                    _write_rejected(feedback, name, delegated=delegated)
                    update_issue = feedback
                except (ContractViolation, PermissionDenied, BudgetExceeded, ValidationError, SQLiteError) as exc:
                    reason = (
                        str(exc) if isinstance(exc, (ContractViolation, BudgetExceeded, PermissionDenied))
                        else "TOPOLOGY_COMMIT_REJECTED"
                    )
                    code, _, path = reason.partition(" at ")
                    if not path:
                        code, _, path = reason.partition(": ")
                    path = path.partition(": ")[0]
                    feedback = _scoping_issue(
                        code, reason=reason, **({"field_path": path} if path else {})
                    )
                    if isinstance(exc, BudgetExceeded):
                        feedback.setdefault("field_path", "$")
                        resource = _EVIDENCE_BUDGET_ERRORS.get(code)
                        if resource is not None and access is not None:
                            feedback.update(resource=resource.value, available=access.available(resource))
                    _write_rejected(feedback, name, delegated=delegated)
                    update_issue = feedback
                    if isinstance(exc, SQLiteError):
                        hard_stop = "TOPOLOGY_COMMIT_REJECTED"
                else:
                    committed_knowledge |= receipt["status"] == "COMMITTED"
                    messages.append(tool_result(tool_id, receipt))
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id, "status": receipt["status"],
                    })
                    continue
            elif action == "RETURN_RESULT":
                if update_issue is not None and not (
                    turn.use_committed_only and turn.sufficiency == "PARTIAL" and turn.summary is None
                ):
                    feedback = _scoping_issue(
                        "TOPOLOGY_CORRECTION_REQUIRED",
                        reason="The update was not saved. For a partial handoff, set use_committed_only=true "
                               "and put remaining gaps in unresolved or limitations instead of summary.",
                    )
                    messages.append(tool_result(tool_id, {"status": "REJECTED", **feedback}))
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id, "status": "REJECTED",
                        "code": feedback["code"],
                    })
                    continue
                if update_issue is not None:
                    turn = turn.model_copy(update={
                        "limitations": (*turn.limitations, "SAME_BATCH_TOPOLOGY_UPDATE_REJECTED"),
                    })
                messages.append(tool_result(tool_id, {"status": "ACCEPTED"}))
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id, "status": "ACCEPTED",
                })
                audit("scoping_turn", {
                    "round": calls, "action": action, "status": "ACCEPTED",
                    "committed_only": turn.use_committed_only,
                    "handoff_mode": "HOST_ASSISTED_RETURN" if terminal else "AUTONOMOUS_RETURN",
                    **({"rejected_update": update_issue["code"]} if update_issue is not None else {}),
                })
                return turn, "RETURN_RESULT_ASSISTED" if terminal else "RETURN_RESULT", calls
            elif isinstance(turn, ScopingInspectEvidence):
                if access is None:
                    feedback = _scoping_issue("EVIDENCE_ACCESS_UNAVAILABLE")
                elif accesses_left <= 0:
                    feedback = _scoping_issue("SCOPING_EVIDENCE_ACCESS_LIMIT")
                else:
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
                try:
                    read_result = await read(proposal, reads_left > 0)
                    progress, feedback = read_result[:2]
                    observation_id = read_result[2] if len(read_result) > 2 else None
                    parser_updates = read_result[3] if len(read_result) > 3 else None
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
                evidence_feedback = None
                if feedback is None and access is not None and observation_id:
                    hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                    if hint is not None:
                        evidence_feedback = {"status": "AVAILABLE", "archive": hint}
                        if raw_room and accesses_left > 0:
                            archived_size = hint["captured_bytes"]
                            assert isinstance(archived_size, int)
                            size = min(archived_size, MAX_WINDOW_BYTES)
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
                                  "feedback": feedback,
                                  **({"knowledge_committed": False} if name in SCOPING_WRITE_TOOLS and feedback else {}),
                                  **({"observation_id": observation_id} if observation_id else {}),
                                  **({"committed_parser_updates": parser_updates} if parser_updates else {}),
                                  **({"evidence_access_feedback": evidence_feedback}
                                     if evidence_feedback is not None and auto_state is None else {})}), ensure_ascii=False),
            }
            messages.append(message)
            if auto_state is not None:
                pending_tool_deliveries.append((tool_id, auto_state))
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
        if hard_stop:
            return None, hard_stop, calls
        progressed = (
            len(confirmed_material) != material_count
            or coverage_changes != coverage_before
            or len(confirmed_knowledge) != knowledge_count
            or semantic_state() != state_before
        )
        no_progress = 0 if progressed else no_progress + 1
        audit("scoping_turn", {"round": calls, "no_progress": no_progress, "progress": progressed})
        if terminal:
            return None, (
                "SCOPING_MODEL_BUDGET" if available(BudgetResource.LLM_CALL) <= 0
                else "SCOPING_NO_PROGRESS"
            ), calls


def build_scoping_result(
    *,
    delegation_id: str,
    goal: ScopingGoal,
    returned: ScopingReturnResult | None,
    stop_reason: str,
    model_calls: int,
    case_revision: int,
    scope_revision: int,
    topology_refs: tuple[str, ...],
    lead_refs: tuple[str, ...],
    observation_operations: dict[str, str],
    new_evidence: tuple[str, ...],
    new_spans: tuple[str, ...],
    budget_used: dict[str, int],
    allow_raw: bool,
    local_access_available: bool,
    read_limitations: tuple[str, ...] = (),
    unresolved_need_refs: tuple[str, ...] = (),
    relevant_topology: bool = False,
    saved_unresolved_need: bool = False,
    delivered_material: bool = False,
) -> ScopingResult:
    references = tuple(dict.fromkeys(topology_refs))
    spans = tuple(dict.fromkeys(new_spans))
    evidence = tuple(dict.fromkeys(new_evidence))
    observations = tuple(observation_operations)
    material = bool(
        relevant_topology or references or lead_refs or saved_unresolved_need
        or (goal.mode == "INITIAL_SCOPE" and returned is not None and delivered_material)
    )
    answered = (
        returned is not None and returned.sufficiency == "SUFFICIENT"
        and relevant_topology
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
        scope_revision=scope_revision,
        model_calls=model_calls,
        physical_reads=budget_used.get(BudgetResource.NETWORK_READ.value, 0),
        evidence_accesses=budget_used.get(BudgetResource.EVIDENCE_ACCESS.value, 0),
        budget_used=budget_used,
        observation_refs=observations, evidence_refs=evidence, span_refs=spans,
        summary=returned.summary if returned else None,
        topology_refs=references[:RESULT_RELATION_LIMIT],
        lead_refs=lead_refs[:RESULT_RELATION_LIMIT],
        unresolved_need_refs=unresolved_need_refs,
        agent_sufficiency=returned.sufficiency if returned else None,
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
