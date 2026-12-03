"""Host admission and bounded dispatch for the existing Scoping Agent."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from json import dumps, loads
from math import isfinite

from pydantic import JsonValue, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.evidence_access import EvidenceAccess
from anthill.contracts.case import TaskContract
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource, ObjectType
from anthill.contracts.errors import BudgetExceeded, ContractViolation
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.paths import PathGoal, PathKind
from anthill.contracts.relations import NetworkRelation, RelationOrigin, object_fingerprint
from anthill.contracts.scoping import (
    RelationApplicability,
    ScopingGoal,
    ScopingResult,
    ScopingReturnResult,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    argument_failure,
    compact_context_capabilities,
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
from anthill.network.relation_projection import object_within_devices


def _scoping_context_view(context: ContextPack) -> dict:
    view = context.model_dump(mode="json", exclude_defaults=True, exclude={
        "hypothesis_lineage": True,
        "epistemic_state": {
            "hypotheses": {"__all__": {"audits", "revisions"}},
            "critical_unknowns": {"__all__": {"questions"}},
        },
    })
    compact_context_capabilities(view)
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
AUTO_ECHO_ITEM_BYTES = 4096
AUTO_ECHO_BATCH_BYTES = 8192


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


def _eligible_relation_refs(context: ContextPack) -> set[str]:
    return {
        row.relation.relation_id for row in context.network_context.relevant_relations
        if row.applicability is RelationApplicability.CURRENT and row.relation.origin in (
            RelationOrigin.OBSERVATION_DERIVED, RelationOrigin.CHECKER_DERIVED,
        )
    }


def scoping_return_issue(
    result: ScopingReturnResult,
    context: ContextPack,
    access: EvidenceAccess | None,
    observed: set[str],
    retrieved: set[str],
    active: frozenset[str],
    prior_candidates: set[str],
    delivered_spans: set[str] | None = None,
    *,
    boundary_devices: frozenset[str],
) -> dict[str, JsonValue] | None:
    relations = _eligible_relation_refs(context)
    candidates = {
        row.record_ref for group in context.network_context.relation_groups for row in group.sources
        if row.candidate is not None
    } | prior_candidates
    revisions = [candidate.revises for candidate in result.candidates if candidate.revises]
    evidence_refs = set(result.evidence_refs)
    span_refs = set(result.span_refs)
    for candidate in result.candidates:
        evidence_refs.update(candidate.evidence_refs)
        span_refs.update(candidate.span_refs)
    current = ({
        row.evidence_id for row in context.evidence_summary
        if row.active and row.epoch_match is EpochMatch.MATCH
    } | retrieved) & active
    checks = (
        ("SCOPING_RELATION_NOT_CURRENT_IN_CONTEXT", "relation_refs", set(result.relation_refs) - relations,
         relations, "Cite current observed or Checker-derived relations from relevant_relations. "
         "Report user topology as a lead."),
        ("SCOPING_INVALID_EVIDENCE_REF", "evidence_refs", evidence_refs - current, current,
         "Use current Evidence IDs in context_pack.evidence_summary or use INSPECT_EVIDENCE to retrieve Evidence."),
        ("SCOPING_INVALID_SPAN_REF", "span_refs",
         {ref for ref in span_refs if access is None or not access.delivered_span(ref, substantive=True)
          or (delivered_spans is not None and ref not in delivered_spans)},
         {row.span_id for row in context.retained_spans
          if access is not None and access.delivered_span(row.span_id, substantive=True)},
         "Use INSPECT_EVIDENCE and cite a current, delivered stdout window with substantive content."),
        ("SCOPING_INVALID_OBSERVATION_REF", "observation_refs", set(result.observation_refs) - observed,
         observed, "Use observation_summary or INSPECT_EVIDENCE with list_observations. "
         "Observation IDs locate collection records."),
        ("SCOPING_INVALID_CANDIDATE_REVISION", "candidates.revises",
         (set(revisions) - candidates) | {ref for ref in revisions if revisions.count(ref) > 1},
         candidates, "Cite a delivered candidate ID once per proposal or omit revises for a new candidate."),
    )
    issues: list[JsonValue] = []
    for index, candidate in enumerate(result.candidates):
        if not any(object_within_devices(endpoint, boundary_devices) for endpoint in (
            candidate.source_object, candidate.target_object,
        )):
            issues.append({
                "code": "SCOPING_CANDIDATE_OUTSIDE_BOUNDARY",
                "field_path": f"candidates[{index}]",
                "invalid_refs": [],
                "available_refs": sorted(boundary_devices),
                "allowed_corrections": [
                    "Anchor the relation to an endpoint within the delegation. An external endpoint remains an unverified lead.",
                ],
            })
    for code, field, invalid, available, correction in checks:
        if invalid:
            issues.append({
                "code": code, "field_path": field, "invalid_refs": sorted(invalid),
                "available_refs": sorted(available)[:12], "allowed_corrections": [correction],
            })
    if not issues:
        return None
    first = issues[0]
    assert isinstance(first, dict)
    return _scoping_issue(
        str(first["code"]), field_path=first["field_path"], invalid_refs=first["invalid_refs"],
        available_refs=first["available_refs"], allowed_corrections=first["allowed_corrections"],
        issues=issues, reason="The return contains inadmissible references.",
        next_step="Correct each citation. A return may contain only unresolved questions and suggestions.",
    )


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
    active_evidence_ids: Callable[[], frozenset[str]],
    remaining_calls: Callable[[], int | None],
    seconds: Callable[[], float],
    audit: Callable[[str, dict[str, JsonValue]], None],
    limits: InitialScopingLimits | None = None,
    check_retry: Callable[[], None] = lambda: None,
    charge_model_call: Callable[[], None] | None = None,
    remaining_reads: Callable[[], int] | None = None,
    current_read_operations: Callable[[], dict[str, list[str]]] | None = None,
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
    observed = set(goal.observation_refs)
    retrieved: set[str] = set()
    prior_candidates: set[str] = set()
    pending_tool_deliveries = []
    pending_hints = []
    max_rounds = limits.max_turns if limits else agent.max_investigation_turns
    max_reads = limits.max_reads if limits else MAX_READS
    max_accesses = limits.max_accesses if limits else MAX_ACCESSES
    max_no_progress = limits.max_no_progress if limits else MAX_NO_PROGRESS
    reserved_calls = 3 if limits else 1
    reserved_reads = INITIAL_DIAGNOSIS_READ_RESERVE if limits else 0
    while calls < max_rounds:
        if seconds() <= 0:
            return None, "SCOPING_DEADLINE", calls
        remaining = remaining_calls()
        if remaining is not None and remaining <= reserved_calls:
            return None, "DIAGNOSIS_MODEL_CALL_RESERVED", calls

        context = pack()
        prepared = access.take_feedback() if access else None
        reads_left = reads_available()
        accesses_left = min(
            access.available(BudgetResource.EVIDENCE_ACCESS) if access else 0,
            max_accesses - accesses,
        )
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
            "candidate_refs": [
                row.record_ref for group in context.network_context.relation_groups
                for row in group.sources if row.candidate is not None
            ],
        })
        try:
            async with timeout(max(0, seconds())):
                payload = {
                    "delegation_id": delegation_id,
                    "mode": goal.mode,
                    "scoping_goal": goal.model_dump(mode="json", exclude_defaults=True),
                    "authorized_boundary_devices": sorted(devices),
                    "context_pack": _scoping_context_view(context),
                    "remaining_network_reads": reads_left,
                    "remaining_evidence_accesses": accesses_left,
                    "remaining_model_turns": min(
                        max_rounds - calls,
                        remaining - reserved_calls - 1 if remaining is not None else max_rounds,
                    ),
                    "remaining_seconds": max(0, seconds()),
                    "return_eligible_relation_refs": sorted(_eligible_relation_refs(context)),
                    "return_guidance": (
                        "Read hypothesis_refs must cite only hypotheses in this Scoping context; "
                        "leave them empty when none are available. "
                        "Use relation_refs for checked relations. Put reported topology in the summary as a lead. "
                        "If delivered configuration or raw spans suggest a relationship, submit a candidate "
                        "with its endpoints, cited sources and conditions even when no checked relation or "
                        "direct capability is available. Observation refs locate collection records. Report unresolved "
                        "questions, limitations and suggested steps independently. Continue if an "
                        "available investigation could resolve a material structural gap."
                    ),
                    "admission_feedback": feedback,
                }
                operations = context.authorized_investigation.get("network_read_operations_by_device", {})
                device_operations = {
                    name: frozenset(op for op in ops if op != "READ_CLI")
                    for name, ops in operations.items() if ops
                }
                availability = ScopingToolAvailability(
                    device_operations=device_operations,
                    network_reads_available=True,
                    cli_available=any("READ_CLI" in ops for ops in operations.values()),
                    cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                    evidence_available=accesses_left > 0,
                    relations_available=bool(access and getattr(access, "relations", None) is not None),
                    skills_available=True,
                    hypothesis_refs=frozenset(row.ref for row in context.epistemic_state.hypotheses),
                )
                # Preserve the complete latest tool exchange, including parallel calls.
                last_assistant = next(
                    (index for index in range(len(messages) - 1, -1, -1)
                     if messages[index].get("role") == "assistant"),
                    None,
                )
                messages = messages[last_assistant:] if last_assistant is not None else []
                messages.append({"role": "user", "content": dumps(agent.project_payload(payload), ensure_ascii=False)})
                invocation = f"{delegation_id}:{calls}"
                delivered_context = context
                sent_tool_deliveries = []

                def prepare(wire: object, fits: Callable[[object], bool]) -> object:
                    nonlocal sent_tool_deliveries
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
                    seen: set[tuple] = set()
                    capacity = access.raw_turn_capacity()
                    sent_tool_deliveries = []

                    def set_feedback(message: dict, result: dict, *, direct: bool = False) -> dict:
                        nonlocal capacity
                        # Test the request with this payload in place. Later tool
                        # messages initially contain metadata only.
                        keys = seen.copy()
                        selected = EvidenceAccess.bound_feedback(result, keys, capacity)
                        content = loads(message["content"])
                        target = content["context_pack"] if direct else content

                        def put(value: dict) -> None:
                            target["evidence_access_feedback"] = value
                            message["content"] = dumps(agent.project_payload(content), ensure_ascii=False)

                        put(selected)
                        if not fits(projected):
                            selected = {"status": "REJECTED", "operation": result.get("operation"),
                                        "code": "MODEL_INPUT_CAPACITY"}
                            put(selected)
                        else:
                            seen.update(keys)
                        capacity -= EvidenceAccess.projection_bytes(selected)
                        return selected

                    if prepared is not None:
                        direct = access.prepare_delivery(prepared, delivery.invocation + ":direct")
                        set_feedback(projected[-1], direct, direct=True)
                    for index, (message, state) in enumerate(pending_tool_deliveries):
                        state = access.revalidate_detached(
                            state, f"{delivery.invocation}:tool:{index}",
                        )
                        set_feedback(by_call[message["tool_call_id"]], state[0])
                        sent_tool_deliveries.append(state)
                    for message, observation_id in pending_hints:
                        sent = by_call[message["tool_call_id"]]
                        content = loads(sent["content"])
                        hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                        content["evidence_access_feedback"] = (
                            {**content["evidence_access_feedback"], "archive": hint} if hint else
                            {"status": "REJECTED", "code": "EVIDENCE_NOT_AUTHORIZED"}
                        )
                        sent["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
                    return projected

                def dispatch(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    if access:
                        access.dispatch_working_set(
                            invocation, current.get("context_pack", {}).get("evidence_access_feedback"),
                            [], tool_feedback=[
                                row["evidence_access_feedback"] for row in tool_results
                                if isinstance(row.get("evidence_access_feedback"), dict)
                            ],
                        )

                def confirm(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    nonlocal delivered_context
                    wire = current.get("context_pack", {})
                    direct = wire.get("evidence_access_feedback")
                    batch = [row["evidence_access_feedback"] for row in tool_results
                             if isinstance(row.get("evidence_access_feedback"), dict)]
                    if access:
                        access.delivered(direct, invocation)
                        windows = {"windows": [item for row in batch
                                               for item in row.get("windows", [])]}
                        for state in sent_tool_deliveries:
                            access.deliver_detached(state, invocation, sent=windows)
                        for row in batch:
                            if row.get("operation") == "query_topology":
                                access.delivered(row, invocation)
                    sent_evidence = {row["evidence_id"] for row in wire.get("evidence_summary", [])
                                     if row.get("fact")}
                    delivered_context = context.model_copy(update={"evidence_summary": tuple(
                        row for row in context.evidence_summary if row.evidence_id in sent_evidence
                    )})
                    retrieved.update(
                        row.evidence_id for row in delivered_context.evidence_summary
                        if row.active and row.epoch_match is EpochMatch.MATCH
                        and row.fact.get("kind") != "raw_cli"
                    )
                    observed.update(row["observation_id"] for row in wire.get("observation_summary", []))
                    for sent in ([direct] if isinstance(direct, dict) else []) + batch:
                        expanded = sent.get("relation_group")
                        if isinstance(expanded, dict):
                            prior_candidates.update(
                                row["record_ref"] for row in expanded.get("sources", [])
                                if row.get("candidate") and "record_ref" in row
                            )
                        normalized = sent.get("normalized_evidence")
                        if (
                            isinstance(normalized, dict) and normalized.get("fact")
                            and sent.get("active") is True and sent.get("epoch_match") == "MATCH"
                        ):
                            retrieved.add(normalized["evidence_id"])
                        for key in ("observations", "windows"):
                            observed.update(row["observation_id"] for row in sent.get(key, [])
                                            if "observation_id" in row)
                    if wire.get("knowledge_slices"):
                        audit("scoping_knowledge_delivered", {
                            "invocation": invocation,
                            "knowledge_refs": [SkillSessionState.canonical_ref(item)
                                               for item in context.knowledge_slices],
                        })

                def retry(wire: object, _attempt: int) -> object:
                    nonlocal calls
                    left = remaining_calls()
                    if calls >= max_rounds or (left is not None and left <= reserved_calls):
                        raise ModelCallFailed("SCOPING_MODEL_RETRY_LIMIT")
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
                    invocation = f"{delegation_id}:{calls}"
                    delivery.invocation = invocation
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
                    if any(name == "return_result" for name, _ in parsed[:-1]):
                        raise tool_failure(
                            "REPORT_MUST_BE_LAST", "tool_calls", "Put the Scoping report last in the batch.",
                        )
                except ModelCallFailed as exc:
                    messages[-1:] = rejected_exchange(
                        "Previous Scoping actions.", assistant, calls_in_response, exc,
                    )[1:]
                    audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": error_result(exc)})
                    no_progress += 1
                    if no_progress >= max_no_progress:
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
            if no_progress >= max_no_progress:
                return None, "SCOPING_INVALID_MODEL_OUTPUT", calls
            continue
        delivered_spans = ({span.span_id for span in access.spans(limit=None)
                            if access.delivered_span(span.span_id, substantive=True)} if access else set())
        batch_echo_bytes = 0
        for tool_call, (name, arguments) in zip(calls_in_response, parsed, strict=True):
            if seconds() <= 0:
                return None, "SCOPING_DEADLINE", calls
            tool_id = tool_call["id"]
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
                device_operations={name: frozenset(op for op in ops if op != "READ_CLI")
                                   for name, ops in operations.items() if ops},
                network_reads_available=True,
                cli_available=any("READ_CLI" in ops for ops in operations.values()),
                cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                evidence_available=accesses_left > 0, skills_available=True,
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
                no_progress += 1
                if no_progress >= max_no_progress:
                    return None, "SCOPING_INVALID_MODEL_OUTPUT", calls
                continue
            action = turn.kind
            if action == "RETURN_RESULT":
                feedback = scoping_return_issue(
                    turn, delivered_context, access, observed, retrieved, active_evidence_ids(), prior_candidates,
                    delivered_spans, boundary_devices=frozenset(devices),
                )
                if feedback is None:
                    audit("scoping_turn", {"round": calls, "action": action, "status": "ACCEPTED"})
                    return turn, "RETURN_RESULT", calls
            elif action == "INSPECT_EVIDENCE":
                if access is None:
                    feedback = _scoping_issue("EVIDENCE_ACCESS_UNAVAILABLE")
                elif accesses_left <= 0:
                    feedback = _scoping_issue("SCOPING_EVIDENCE_ACCESS_LIMIT")
                else:
                    accesses += 1
                    progress = access.execute(turn.request)
                    rejection = access.rejection_code
                    feedback = None if rejection is None else _scoping_issue(rejection)
                    state = access.detach_feedback()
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
                        return None, "SCOPING_DEADLINE", calls
                    if _issue_code(feedback) == "RAW_OUTPUT_ARCHIVE_FAILED":
                        return None, "RAW_OUTPUT_ARCHIVE_FAILED", calls
                    evidence_feedback = None
                    if feedback is None and access is not None and observation_id:
                        hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                        if hint is not None:
                            evidence_feedback = {"status": "AVAILABLE", "archive": hint}
                            capacity = min(AUTO_ECHO_ITEM_BYTES, AUTO_ECHO_BATCH_BYTES - batch_echo_bytes)
                            if capacity > 0 and accesses_left > 0:
                                size = min(int(hint["captured_bytes"]), capacity)
                                accesses += 1
                                request = EvidenceAction.model_validate({
                                    "operation": "read", "observation_ids": [observation_id],
                                    "stream": "stdout", "byte_range": [0, size],
                                })
                                access.execute(request)
                                state = access.detach_feedback()
                                if state is not None:
                                    evidence_feedback = agent.project_payload({**state[0], "archive": hint})
                                    if isinstance(evidence_feedback, dict):
                                        auto_state = (evidence_feedback, *state[1:])
                                        windows = evidence_feedback.get("windows", [])
                                        batch_echo_bytes += sum(len(row.get("text", "").encode())
                                            for row in windows if isinstance(row, dict)
                                            and isinstance(row.get("text"), str))
                            else:
                                evidence_feedback["code"] = ("SCOPING_ECHO_BATCH_LIMIT" if capacity <= 0
                                                             else "SCOPING_EVIDENCE_ACCESS_LIMIT")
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
            no_progress = 0 if progress else no_progress + 1
            if no_progress >= max_no_progress:
                stop = _issue_code(feedback) or "SCOPING_NO_PROGRESS"
                return None, stop, calls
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
    selected_relations: tuple[NetworkRelation, ...],
    observation_operations: dict[str, str],
    active_evidence_ids: frozenset[str],
    new_evidence: tuple[str, ...],
    new_spans: tuple[str, ...],
    budget_used: dict[str, int],
    allow_raw: bool,
    local_access_available: bool,
    usable_observation_refs: frozenset[str] = frozenset(),
    read_limitations: tuple[str, ...] = (),
) -> ScopingResult:
    relations = tuple({
        row.relation_id: row for row in (*selected_relations, *new_relations)
    }.values())
    visible_relations = relations[:RESULT_RELATION_LIMIT]
    known = {object_fingerprint(obj) for obj in goal.known_objects}
    objects = {
        object_fingerprint(obj): obj for row in visible_relations
        for obj in (row.source_object, row.target_object) if object_fingerprint(obj) not in known
    }
    candidates = returned.candidates if returned else ()
    spans = tuple(dict.fromkeys((
        *(returned.span_refs if returned else ()), *new_spans,
        *(ref for candidate in candidates for ref in candidate.span_refs),
    )))
    evidence = tuple(dict.fromkeys((
        *(returned.evidence_refs if returned else ()),
        *(ref for candidate in candidates for ref in candidate.evidence_refs),
        *(ref for row in visible_relations for ref in row.source_refs
          if ref in active_evidence_ids),
        *new_evidence,
    )))
    observations = tuple(dict.fromkeys((*observation_operations, *(returned.observation_refs if returned else ()))))
    usable_observation = bool(usable_observation_refs.intersection(observations))
    def related_to_anchor(row: NetworkRelation) -> bool:
        if row.origin not in (RelationOrigin.OBSERVATION_DERIVED, RelationOrigin.CHECKER_DERIVED):
            return False
        if returned is None or row.relation_id not in returned.relation_refs:
            return False
        for anchor in goal.known_objects:
            for endpoint in (row.source_object, row.target_object):
                if anchor == endpoint:
                    return True
                if anchor.object_type == ObjectType.DEVICE and (
                    anchor.identity.get("device", "").upper()
                    == endpoint.identity.get("device", "").upper()
                ) and anchor.identity.get("device"):
                    return True
        return False

    answered = returned is not None and not returned.unresolved and bool(
        any(related_to_anchor(row) for row in selected_relations)
        or returned.evidence_refs or returned.span_refs or candidates
        or usable_observation_refs.intersection(returned.observation_refs)
    )
    unresolved = returned.unresolved if returned is not None else goal.structural_unknowns
    return ScopingResult(
        delegation_id=delegation_id, goal=goal,
        outcome=(
            "ANSWERED" if answered
            else "PARTIAL" if visible_relations or evidence or spans or usable_observation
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
        candidates=candidates,
        suggested_next_steps=returned.suggested_next_steps if returned else (),
        discovered_objects=tuple(objects.values()),
        omitted_relations=len(relations) - len(visible_relations),
        unresolved=unresolved,
        limitations=tuple(dict.fromkeys((
            *(returned.limitations if returned else ()),
            *read_limitations,
            *(("MODEL_RAW_OUTPUT_NOT_AUTHORIZED",) if not allow_raw else ()),
            *(("EVIDENCE_ACCESS_UNAVAILABLE",) if not local_access_available else ()),
            *(("LLDP_REPORTS_LOCAL_ADJACENCY_ONLY",)
              if READ_LLDP_NEIGHBORS in observation_operations.values() else ()),
        ))),
    )
