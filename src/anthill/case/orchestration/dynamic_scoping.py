"""Host admission and bounded dispatch for the existing Scoping Agent."""

from asyncio import timeout
from collections.abc import Awaitable, Callable, Collection
from json import dumps

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.evidence_access import EvidenceAccess
from anthill.contracts.case import TaskContract
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.diagnosis import DiagnosisReadProposal
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded, ContractViolation
from anthill.contracts.relations import NetworkRelation, RelationOrigin, object_fingerprint
from anthill.contracts.scoping import (
    RelationApplicability,
    ScopingFindings,
    ScopingGoal,
    ScopingResult,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.network.frr import READ_LLDP_NEIGHBORS

SCOPING_ROLE = "diagnosis.scoping"
MAX_READS = 4
MAX_ACCESSES = 12
MAX_NO_PROGRESS = 2
SCOPING_SECONDS = 60
RESULT_RELATION_LIMIT = 16


def scoping_goal_key(goal: ScopingGoal) -> str:
    data = goal.model_dump(mode="json", exclude={
        "observation_refs", "span_refs", "relation_refs", "evidence_refs",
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


def validate_scoping_findings(
    findings: ScopingFindings,
    context: ContextPack,
    access: EvidenceAccess | None,
    observed: set[str],
    retrieved: set[str],
    active: frozenset[str],
    prior_candidates: set[str] | None = None,
) -> None:
    if not set(findings.relation_refs) <= {
        row.relation.relation_id for row in context.network_context.relevant_relations
        if row.applicability is RelationApplicability.CURRENT and row.relation.origin in (
            RelationOrigin.OBSERVATION_DERIVED, RelationOrigin.CHECKER_DERIVED,
        )
    }:
        raise ContractViolation("SCOPING_RELATION_NOT_CURRENT_IN_CONTEXT")
    visible_candidates = {
        row.record_ref for group in context.network_context.relation_groups for row in group.sources
        if row.candidate is not None
    } | (prior_candidates or set())
    corrections = [candidate.revises for candidate in findings.candidates if candidate.revises]
    if len(corrections) != len(set(corrections)) or not set(corrections) <= visible_candidates:
        raise ContractViolation("SCOPING_INVALID_CANDIDATE_REVISION")
    evidence_refs = set(findings.evidence_refs)
    span_refs = set(findings.span_refs)
    for candidate in findings.candidates:
        evidence_refs.update(candidate.evidence_refs)
        span_refs.update(candidate.span_refs)
    current = {
        row.evidence_id for row in context.evidence_summary
        if row.active and row.epoch_match is EpochMatch.MATCH
    } | (retrieved & active)
    if not evidence_refs <= current:
        raise ContractViolation("SCOPING_EVIDENCE_NOT_CURRENT_IN_CONTEXT")
    if not set(findings.observation_refs) <= observed:
        raise ContractViolation("SCOPING_INVALID_OBSERVATION_REF")
    if any(access is None or not access.has_span(ref) for ref in span_refs):
        raise ContractViolation("SCOPING_INVALID_SPAN_REF")


async def investigate_structure(
    *,
    agent: ModelScopingAgent,
    delegation_id: str,
    goal: ScopingGoal,
    pack: Callable[[], ContextPack],
    read: Callable[[DiagnosisReadProposal], Awaitable[tuple[bool, str | None]]],
    access: EvidenceAccess | None,
    budget: BudgetLedger,
    active_evidence_ids: Callable[[], frozenset[str]],
    remaining_calls: Callable[[], int | None],
    seconds: Callable[[], float],
    audit: Callable[[str, dict[str, JsonValue]], None],
) -> tuple[ScopingFindings | None, str, int]:
    """Execute one serial assignment against the remaining global budget."""
    initial_reads = budget.used.get(BudgetResource.NETWORK_READ, 0)
    devices = {name.upper() for name in goal.boundary_devices}
    no_progress = accesses = calls = 0
    feedback: str | None = None
    blocked_resources: set[str] = set()
    observed = set(goal.observation_refs)
    retrieved: set[str] = set()
    prior_candidates: set[str] = set()
    max_rounds = agent.max_investigation_turns
    for _ in range(max_rounds):
        if seconds() <= 0:
            return None, "SCOPING_DEADLINE", calls
        remaining = remaining_calls()
        if remaining is not None and remaining <= 1:
            return None, "DIAGNOSIS_MODEL_CALL_RESERVED", calls

        context = pack()
        prepared = access.take_feedback() if access else None
        if prepared is not None:
            context = context.model_copy(update={"evidence_access_feedback": prepared})
        reads_left = min(
            budget.available(BudgetResource.NETWORK_READ),
            MAX_READS - (budget.used.get(BudgetResource.NETWORK_READ, 0) - initial_reads),
        )
        accesses_left = min(
            budget.available(BudgetResource.EVIDENCE_ACCESS), MAX_ACCESSES - accesses,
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
                turn = await agent.investigate_turn({
                    "delegation_id": delegation_id,
                    "scoping_goal": goal.model_dump(mode="json", exclude_defaults=True),
                    "authorized_boundary_devices": sorted(devices),
                    "context_pack": context.model_dump(mode="json", exclude_defaults=True),
                    "remaining_network_reads": reads_left,
                    "remaining_evidence_accesses": accesses_left,
                    "remaining_model_turns": min(
                        max_rounds - calls, remaining - 2 if remaining is not None else max_rounds,
                    ),
                    "remaining_seconds": max(0, seconds()),
                    "admission_feedback": feedback,
                })
        except TimeoutError:
            return None, "SCOPING_DEADLINE", calls
        except BudgetExceeded:
            return None, "SCOPING_MODEL_BUDGET", calls
        except ModelCallFailed as exc:
            if str(exc) == "LLM_CASE_DEADLINE":
                return None, "SCOPING_DEADLINE", calls
            if not str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                return None, "SCOPING_MODEL_FAILED", calls
            feedback = "SCOPING_INVALID_MODEL_OUTPUT"
            audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": feedback})
            no_progress += 1
            if no_progress >= MAX_NO_PROGRESS:
                return None, feedback, calls
            continue
        if access:
            access.delivered(prepared, f"{delegation_id}:{calls}")
        observed.update(row.observation_id for row in context.observation_summary)
        if prepared:
            expanded = prepared.get("relation_group")
            if isinstance(expanded, dict) and isinstance(sources := expanded.get("sources"), list):
                prior_candidates.update(
                    ref for row in sources if isinstance(row, dict) and row.get("candidate")
                    and isinstance(ref := row.get("record_ref"), str)
                )
            normalized = prepared.get("normalized_evidence")
            if (
                isinstance(normalized, dict) and prepared.get("active") is True
                and prepared.get("epoch_match") == "MATCH"
                and isinstance(evidence_id := normalized.get("evidence_id"), str)
            ):
                retrieved.add(evidence_id)
            for key in ("observations", "windows"):
                rows = prepared.get(key)
                if isinstance(rows, list):
                    observed.update(
                        ref for row in rows if isinstance(row, dict)
                        and isinstance(ref := row.get("observation_id"), str)
                    )
        progress = False
        feedback = None
        if turn.return_result:
            action = "RETURN_RESULT"
            try:
                validate_scoping_findings(
                    turn.return_result, context, access, observed, retrieved, active_evidence_ids(),
                    prior_candidates,
                )
            except ContractViolation as exc:
                feedback = str(exc)
            else:
                audit("scoping_turn", {"round": calls, "action": action, "status": "ACCEPTED"})
                return turn.return_result, "RETURN_RESULT", calls
        elif turn.inspect_evidence:
            action = "INSPECT_EVIDENCE"
            if access is None:
                feedback = "EVIDENCE_ACCESS_UNAVAILABLE"
                blocked_resources.add(action)
            elif accesses_left <= 0:
                feedback = "SCOPING_EVIDENCE_ACCESS_LIMIT"
                blocked_resources.add(action)
            else:
                accesses += 1
                progress = access.execute(turn.inspect_evidence)
        else:
            action = "READ_NETWORK"
            proposal = turn.read_network
            assert proposal is not None
            if proposal.device.upper() not in devices:
                feedback = "SCOPING_READ_OUTSIDE_BOUNDARY"
            elif reads_left <= 0:
                feedback = "SCOPING_NETWORK_READ_LIMIT"
                blocked_resources.add(action)
            else:
                progress, feedback = await read(proposal)
                if feedback == "RAW_OUTPUT_ARCHIVE_FAILED":
                    return None, feedback, calls
        audit("scoping_turn", {
            "round": calls, "action": action, "status": "REJECTED" if feedback else "EXECUTED",
            "reason": feedback, "progress": progress,
        })
        no_progress = 0 if progress else no_progress + 1
        if no_progress >= MAX_NO_PROGRESS:
            return None, feedback or "SCOPING_NO_PROGRESS", calls
        if blocked_resources == {"READ_NETWORK", "INSPECT_EVIDENCE"}:
            return None, "SCOPING_INVESTIGATION_BUDGET", calls
    return None, "SCOPING_MODEL_TURN_LIMIT", calls


def build_scoping_result(
    *,
    delegation_id: str,
    goal: ScopingGoal,
    findings: ScopingFindings | None,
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
    candidates = findings.candidates if findings else ()
    spans = tuple(dict.fromkeys((
        *(findings.span_refs if findings else ()), *new_spans,
        *(ref for candidate in candidates for ref in candidate.span_refs),
    )))
    evidence = tuple(dict.fromkeys((
        *(findings.evidence_refs if findings else ()),
        *(ref for candidate in candidates for ref in candidate.evidence_refs),
        *(ref for row in visible_relations for ref in row.source_refs
          if ref in active_evidence_ids),
        *new_evidence,
    )))[:32]
    answered = findings is not None and findings.answered and bool(selected_relations)
    unresolved = (
        () if answered else findings.unresolved if findings and findings.unresolved
        else goal.structural_unknowns
    )
    return ScopingResult(
        delegation_id=delegation_id, goal=goal,
        outcome=(
            "ANSWERED" if answered
            else "PARTIAL" if visible_relations or evidence or spans
            else "BLOCKED"
        ),
        stop_reason=stop_reason, case_revision=case_revision,
        scope_revision=scope_revision, network_revision=network_revision,
        model_calls=model_calls,
        physical_reads=budget_used.get(BudgetResource.NETWORK_READ.value, 0),
        evidence_accesses=budget_used.get(BudgetResource.EVIDENCE_ACCESS.value, 0),
        budget_used=budget_used,
        observation_refs=tuple(dict.fromkeys((
            *observation_operations, *(findings.observation_refs if findings else ()),
        ))),
        evidence_refs=evidence, span_refs=spans, relations=visible_relations, findings=findings,
        discovered_objects=tuple(objects.values()),
        omitted_relations=len(relations) - len(visible_relations),
        unresolved=unresolved,
        limitations=tuple(dict.fromkeys((
            *(findings.limitations if findings else ()),
            *(("MODEL_RAW_OUTPUT_NOT_AUTHORIZED",) if not allow_raw else ()),
            *(("EVIDENCE_ACCESS_UNAVAILABLE",) if not local_access_available else ()),
            *(("LLDP_REPORTS_LOCAL_ADJACENCY_ONLY",)
              if READ_LLDP_NEIGHBORS in observation_operations.values() else ()),
        ))),
    )
