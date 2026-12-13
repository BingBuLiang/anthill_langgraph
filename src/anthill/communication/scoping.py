"""Bind formal Scoping handoffs to observed execution facts."""

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping

from pydantic import TypeAdapter, ValidationError

from anthill.communication.messages import (
    AgentEndpoint,
    CommunicationAction,
    ContextStatement,
    HandoffEnvelope,
    NonBlank,
    ReportEnvelope,
    RequestEnvelope,
    SCOPING_ROLE,
    ScopingHandoffPayload,
    ScopingReportPayload,
    ScopingRequestFields,
    ScopingRequestPayload,
    UnresolvedPremise,
    communication_message_id,
    root_task_ref,
)
from anthill.case.records import CaseRecord
from anthill.host.resources import BudgetResource
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.agents.scoping.actions import DirectedScopingReturn, InitialScopingHandoff
from anthill.host.scoping_records import ScopingGoal, ScopingResult, ScopingReturnTrigger

RESULT_RELATION_LIMIT = 16


def build_scoping_result(
    *,
    delegation_id: str,
    goal: ScopingGoal | None,
    returned: InitialScopingHandoff | DirectedScopingReturn | None,
    stop_reason: str,
    model_calls: int,
    case_revision: int,
    scope_revision: int,
    topology_refs: tuple[str, ...],
    observation_operations: dict[str, str],
    new_evidence: tuple[str, ...],
    new_spans: tuple[str, ...],
    budget_used: dict[str, int],
    relevant_topology: bool = False,
    research_topology: bool = False,
    delivered_material: bool = False,
    return_trigger: ScopingReturnTrigger | None = None,
) -> ScopingResult:
    references = tuple(dict.fromkeys(topology_refs))
    spans = tuple(dict.fromkeys(new_spans))
    evidence = tuple(dict.fromkeys(new_evidence))
    observations = tuple(observation_operations)
    material = bool(relevant_topology or references or (returned is not None and delivered_material))
    answered = relevant_topology and (
        isinstance(returned, InitialScopingHandoff) and returned.handoff_readiness == "SUFFICIENT"
    )
    return ScopingResult(
        delegation_id=delegation_id, goal=goal,
        outcome=(
            "ANSWERED" if answered
            else "PARTIAL" if material
            else "BLOCKED"
        ),
        stop_reason=stop_reason, return_trigger=return_trigger, case_revision=case_revision,
        scope_revision=scope_revision,
        model_calls=model_calls,
        physical_reads=budget_used.get(BudgetResource.NETWORK_READ.value, 0),
        evidence_accesses=budget_used.get(BudgetResource.EVIDENCE_ACCESS.value, 0),
        budget_used=budget_used,
        observation_refs=observations, evidence_refs=evidence, span_refs=spans,
        topology_refs=references if research_topology else references[:RESULT_RELATION_LIMIT],
    )


def require_scoping_wire(
    wire: dict, initial_handoff: Callable[[], HandoffEnvelope | None],
    directed_reports: Mapping[str, Callable[[], dict | None]],
) -> HandoffEnvelope | None:
    """Re-read the authorized originals on each check, including history reuse."""
    envelope = None
    if handoff := wire.get("initial_handoff"):
        envelope = initial_handoff()
        if envelope is None or envelope.model_dump(mode="json", exclude_none=True) != handoff:
            raise PermissionDenied("SCOPING_HANDOFF_DISCLOSURE_CHANGED")
    for report in wire.get("directed_scoping_reports", ()):
        load = directed_reports.get(report.get("message_id"))
        if load is None or load() != report:
            raise PermissionDenied("SCOPING_REPORT_DISCLOSURE_CHANGED")
    return envelope


def scoping_delivery_events(
    wire: dict, envelope: HandoffEnvelope | None, source: ScopingResult | None,
    events: Iterable[dict], *, case_revision: int, invocation: str,
) -> Iterator[tuple[str, dict]]:
    """Journal a context display separately from formal message delivery and raw receipts."""
    delivered = {
        (event["kind"], event["payload"].get("communication_ref") or event["payload"].get("delegation_id"))
        for event in events if event["kind"] in {
            "scoping_diagnosis_context", "scoping_handoff_delivered", "scoping_report_delivered",
        }
    }
    handoff = wire.get("scoping_result") or {}
    if (
        source is not None and handoff.get("delegation_id") == source.delegation_id
        and ("scoping_diagnosis_context", source.delegation_id) not in delivered
    ):
        yield "scoping_diagnosis_context", {
            "delegation_id": source.delegation_id,
            "case_revision": case_revision,
            "diagnosis_revision": int(invocation.split(":")[1]),
            "invocation": invocation,
            "topology_refs": handoff.get("topology_refs", []),
            "observation_refs": handoff.get("observation_refs", []),
            "evidence_refs": handoff.get("evidence_refs", []),
            "span_refs": handoff.get("span_refs", []),
        }
    if envelope and ("scoping_handoff_delivered", envelope.message_id) not in delivered:
        yield "scoping_handoff_delivered", {
            "invocation": invocation, "communication_ref": envelope.message_id,
            "receiver": envelope.receiver.role,
        }
    for report in wire.get("directed_scoping_reports", ()):
        ref = report["message_id"]
        if ("scoping_report_delivered", ref) not in delivered:
            delivered.add(("scoping_report_delivered", ref))
            yield "scoping_report_delivered", {
                "communication_ref": ref, "invocation": invocation,
                "receiver": "diagnosis.general",
            }


def scoping_request(
    proposal: ScopingRequestFields[str, str], *, case: CaseRecord, revision: int, scope_revision: int,
    devices: Collection[str], sender: AgentEndpoint, action: CommunicationAction,
    correlation: str | None = None,
) -> RequestEnvelope:
    return RequestEnvelope(
        message_id=communication_message_id("REQUEST", case.case_id, sender, action),
        sender=sender, receiver=AgentEndpoint(role=SCOPING_ROLE),
        case_ref=case.case_id, task_ref=root_task_ref(case.case_id, case.task.revision),
        case_revision=revision, scope_revision=scope_revision,
        correlation_ref=correlation, payload=ScopingRequestPayload(
            question=proposal.question, purpose=proposal.purpose, context_cues=proposal.context_cues,
            focus_devices=tuple(dict.fromkeys(item.upper() for item in proposal.focus_devices
                                              if item.upper() in devices)),
        ),
    )


def require_scoping_replay_identity(prior: object, request: RequestEnvelope) -> None:
    """Only an identical action may reuse an existing result, even after Case advancement."""
    if (
        not isinstance(prior, RequestEnvelope)
        or prior.message_id != request.message_id
        or prior.case_ref != request.case_ref
        or prior.sender != request.sender
        or prior.payload != request.payload
        or prior.receiver != request.receiver
        or prior.correlation_ref != request.correlation_ref
        or prior.task_ref != request.task_ref
        or prior.scope_revision != request.scope_revision
    ):
        raise ContractViolation("COMMUNICATION_ACTION_CONFLICT")


def bind_scoping_return(
    result: ScopingResult, returned: InitialScopingHandoff | DirectedScopingReturn | None, *,
    case: CaseRecord, action: CommunicationAction | None, request: RequestEnvelope | None,
    receiver: AgentEndpoint | None, local_only: bool, partial: bool,
) -> tuple[ScopingResult, HandoffEnvelope | ReportEnvelope | None]:
    """Only an actual authored return creates a message. A local handoff stays local."""
    envelope = None
    changes = {}
    if request is not None:
        changes["request_ref"] = request.message_id
    if isinstance(returned, InitialScopingHandoff):
        if request is not None or result.goal is None:
            raise ContractViolation("SCOPING_HANDOFF_CONTEXT_MISMATCH")
        if action is None:
            raise ContractViolation("SCOPING_RETURN_ACTION_REQUIRED")
        cognition = ScopingHandoffPayload.model_validate(returned.model_dump(exclude={"kind"}))
        changes["handoff_admission_partial"] = partial
        if local_only:
            changes["local_payload"] = cognition
        else:
            if receiver is None:
                raise ContractViolation("SCOPING_HANDOFF_RECEIVER_UNAVAILABLE")
            sender = AgentEndpoint(role=SCOPING_ROLE)
            envelope = HandoffEnvelope(
                message_id=communication_message_id("HANDOFF", case.case_id, sender, action),
                sender=sender, receiver=receiver, case_ref=case.case_id,
                task_ref=root_task_ref(case.case_id, case.task.revision),
                case_revision=result.case_revision, scope_revision=result.scope_revision, payload=cognition,
            )
    elif isinstance(returned, DirectedScopingReturn):
        if request is None or not isinstance(request.payload, ScopingRequestPayload) or request.case_ref != case.case_id:
            raise ContractViolation("SCOPING_REQUEST_UNAVAILABLE")
        if action is None:
            raise ContractViolation("SCOPING_RETURN_ACTION_REQUIRED")
        envelope = ReportEnvelope(
            message_id=communication_message_id("REPORT", case.case_id, request.receiver, action),
            sender=request.receiver, receiver=request.sender, case_ref=case.case_id, task_ref=request.task_ref,
            correlation_ref=request.message_id, case_revision=result.case_revision, scope_revision=result.scope_revision,
            payload=ScopingReportPayload.model_validate(returned.model_dump(exclude={"kind"})),
        )
    if envelope is not None:
        changes["communication_ref"] = envelope.message_id
    if changes:
        result = ScopingResult.model_validate(result.model_dump() | changes)
    return result, envelope


def screen_initial_handoff(
    arguments: dict, *, refresh: Callable[[], None], resolve: Callable[[str], tuple[str, str | None]],
) -> tuple[dict | None, dict]:
    """Preserve authored readiness and keep or reject an entire independent entry."""
    fields = {
        "network_context": TypeAdapter(ContextStatement),
        "functional_dependencies": TypeAdapter(ContextStatement),
        "unresolved_premises": TypeAdapter(UnresolvedPremise),
        "limitations": TypeAdapter(NonBlank),
    }
    # Unrecognized top-level fields, list shape or readiness remain ordinary
    # envelope errors; never make them disappear by filtering.
    if (arguments.keys() - (fields.keys() | {"handoff_readiness"})
            or arguments.get("handoff_readiness") not in ("PARTIAL", "SUFFICIENT")
            or any(field in arguments and not isinstance(arguments[field], list) for field in fields)):
        return arguments, {}
    refresh()
    screened = {"handoff_readiness": arguments["handoff_readiness"]}
    accepted: dict[str, list[int]] = {}
    issues = []
    for section, adapter in fields.items():
        approved, indices = [], []
        for i, value in enumerate(arguments.get(section, ())):
            path = f"{section}[{i}]"
            try:
                entry = adapter.validate_python(value)
            except ValidationError as exc:
                loc = exc.errors(include_input=False, include_context=False, include_url=False)[0]["loc"]
                safe_loc = "".join(
                    f"[{p}]" if isinstance(p, int) else f".{p}" if p in {
                        "source_refs", "statement", "epistemic_status", "premise", "impact_on_diagnosis",
                    } else "" for p in loc
                )
                issues.append({"field_path": path + safe_loc, "code": "INVALID_HANDOFF_ENTRY",
                               "suggestion": "Correct or omit this complete entry."})
                continue
            if section == "limitations":
                approved.append(entry)
                indices.append(i)
                continue
            refs = []
            for j, ref in enumerate(entry.source_refs):
                canonical, code = resolve(ref)
                if code is not None:
                    issues.append({"field_path": f"{path}.source_refs[{j}]", "code": code,
                                   "suggestion": (
                                       "Use the supporting window's evidence_ref, a current delivered "
                                       "fact, or a versioned node or edge; not an observation or receipt "
                                       "locator. If unsupported, revise or omit the whole entry."
                                   )})
                    break
                refs.append(canonical)
            else:
                approved.append(entry.model_dump(mode="json") | {"source_refs": refs})
                indices.append(i)
        screened[section] = approved
        if indices:
            accepted[section] = indices
    if not issues:
        return screened, {}
    feedback = {
        "code": issues[0]["code"], "handoff_issues": issues[:16],
        "rejected_entries": len(issues),
        "accepted_indices": {field: indices[:32] for field, indices in accepted.items()},
        "accepted_counts": {field: len(indices) for field, indices in accepted.items()},
    }
    core = bool(screened["network_context"] or screened["functional_dependencies"])
    if (not core and (screened["handoff_readiness"] == "SUFFICIENT"
                      or not screened["unresolved_premises"])):
        return None, {**feedback, "reason": (
            "No eligible sourced context or dependency remains. A partial return can state "
            "specific unresolved premises; only the Agent can change its readiness."
        )}
    return screened, feedback
