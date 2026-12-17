"""Host-owned, bounded repair loop over an existing diagnosis Case."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from json import dumps
from time import monotonic
from typing import cast
from uuid import uuid4

from pydantic import Field, JsonValue, ValidationError

from anthill.case.application import DiagnosisSession
from anthill.case.budget import BudgetLedger
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.base import StrictModel
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded, ContractViolation
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import MeteredStructuredModel, StructuredModel
from anthill.repair.contracts import (
    Analysis,
    Assessment,
    Candidate,
    EvidenceQuery,
    InspectEvidence,
    NoCandidate,
    ReadDevice,
    ReadNetworkDevice,
    RepairTask,
    SynthesisProposal,
)
from anthill.repair.handoff import DiagnosisHandoff, evidence_record, load_handoff
from anthill.repair.reading import RepairReader

RSA = "repair.synthesis"
RAA = "repair.analysis"


class RepairLimits(StrictModel):
    model_calls: int = Field(default=12, ge=1, le=28)
    candidate_revisions: int = Field(default=3, ge=1, le=8)
    consecutive_no_progress: int = Field(default=2, ge=1, le=8)
    seconds: int = Field(default=240, ge=1, le=480)
    network_reads: int = Field(default=6, ge=1, le=16)


class RepairAudit:
    """Append one run's events and carry its optimistic cursor."""

    def __init__(self, store: SQLiteDomainStore, case_id: str, run_id: str) -> None:
        self.store = store
        self.case_id = case_id
        self.run_id = run_id
        self.sequence = 0
        self.candidate_revision = 0

    def append(
        self, kind: str, payload: dict[str, JsonValue], *, pinned_revision: int | None = None,
        persist: Callable[[DomainTransaction], None] | None = None,
    ) -> None:
        with self.store.transaction() as tx:
            if persist is not None:
                persist(tx)
            tx.append_repair_event(
                self.run_id, expected_sequence=self.sequence,
                candidate_revision=(
                    self.candidate_revision if pinned_revision is None else pinned_revision
                ),
                kind=kind, payload=payload,
            )
        self.sequence += 1
        if kind == "candidate":
            self.candidate_revision += 1


def read_repair_run(store: SQLiteDomainStore, run_id: str) -> dict[str, JsonValue]:
    with store.transaction(write=False) as tx:
        try:
            return tx.repair_run(run_id)
        except KeyError as exc:
            raise ContractViolation("REPAIR_RUN_NOT_FOUND") from exc


def _candidate_error(
    candidate: Candidate, devices: frozenset[str], delivered: set[str],
) -> str | None:
    if outside := sorted({change.device.upper() for change in candidate.changes} - devices):
        return f"CHANGE_OUTSIDE_AUTHORIZED_DEVICES: {', '.join(outside)}"
    if set(candidate.evidence_refs) - delivered:
        return "INVALID_EVIDENCE_REF: cite only delivered historical evidence IDs"
    if not candidate.evidence_refs and not candidate.assumptions:
        return "CANDIDATE_BASIS_REQUIRED: cite evidence or explicitly state assumptions"
    return None


def _analysis_error(analysis: Analysis, candidate: Candidate) -> str | None:
    material_issue = any(issue.severity == "MATERIAL" for issue in analysis.issues)
    if analysis.assessment is Assessment.NEEDS_REVISION and not material_issue:
        return "MATERIAL_ISSUE_REQUIRED: identify a concrete issue that requires revision"
    if analysis.assessment is Assessment.ACCEPTABLE and (
        material_issue or analysis.unresolved_questions
        or not candidate.evidence_refs
        or not any(effect.evidence_refs for effect in analysis.effects)
    ):
        return "INSUFFICIENT_ADVISORY_BASIS: resolve blockers and cite evidence for an effect"
    if (
        (analysis.evidence_query is not None or analysis.read_request is not None)
        and analysis.assessment is not Assessment.NEEDS_INVESTIGATION
    ):
        return "UNEXPECTED_EVIDENCE_QUERY: use NEEDS_INVESTIGATION for evidence requests"
    if analysis.evidence_query is not None and analysis.read_request is not None:
        return "MULTIPLE_EVIDENCE_REQUESTS: select one archive query or device read"
    return None


type ChangeSignature = tuple[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]], ...]


def _change_signature(candidate: Candidate) -> ChangeSignature:
    # Preserve order within each device, where command ordering can affect semantics.
    by_device: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for change in candidate.changes:
        blocks = by_device.setdefault(change.device.upper(), [])
        blocks.append((change.context, change.commands))
    return tuple((device, tuple(blocks)) for device, blocks in sorted(by_device.items()))


async def _run_loop(
    audit: RepairAudit,
    model: MeteredStructuredModel,
    roles: AgentRoleRegistry,
    handoff: DiagnosisHandoff,
    operator: dict[str, JsonValue],
    devices: frozenset[str],
    limits: RepairLimits,
    reader: RepairReader | None,
    read_commands: tuple[str, ...],
) -> tuple[str, str, str]:
    candidate: Candidate | None = None
    revision_refs: dict[ChangeSignature, set[str]] = {}
    history: list[dict[str, JsonValue]] = []
    denied_requests: dict[str, JsonValue] = {}
    reviewer_feedback: dict[str, JsonValue] | None = None
    feedback: str | None = None
    no_progress = 0
    role = RSA

    while no_progress < limits.consecutive_no_progress:
        if model.remaining_calls() <= 0:
            return "UNRESOLVED", "MODEL_CALL_BUDGET_EXHAUSTED", "Model call budget exhausted."
        if model.remaining_seconds() <= 0:
            return "UNRESOLVED", "REPAIR_DEADLINE", "Repair deadline reached."

        pinned_revision = audit.candidate_revision
        payload = {
            **handoff.context,
            "operator": operator,
            "primitive": "HANDOFF",
            "source_role": "diagnosis.general",
            "target_role": "repair.synthesis",
            "citable_evidence_refs": sorted(handoff.delivered_refs),
            "additional_historical_evidence": history,
            "candidate_revision": pinned_revision or None,
            "candidate": candidate.model_dump(mode="json") if candidate else None,
            "revision_feedback": reviewer_feedback if role == RSA else None,
            "host_feedback": feedback,
            "device_reads": {
                "enabled": reader is not None,
                "remaining": reader.budget.available(BudgetResource.NETWORK_READ) if reader else 0,
                "readable_devices": sorted(handoff.case.task.readable_devices) if reader else [],
                "command_examples": list(read_commands) if reader and READ_CLI in reader.operations
                else [],
                "denied_requests": list(denied_requests.values()),
                "operations": sorted(reader.operations) if reader else [],
                "config_sections": sorted(reader.config_sections) if reader else [],
            },
        }
        audit.append("agent_call", {"role": role, "calls_remaining": model.remaining_calls()})
        schema = SynthesisProposal if role == RSA else Analysis
        rejection_details: dict[str, JsonValue] = {}
        try:
            proposal = await model.propose(role, roles.get(role).instructions, payload, schema)
            # Backends following StructuredModel normally validate before returning.
            proposal = schema.model_validate(
                proposal.model_dump() if isinstance(proposal, StrictModel) else proposal
            )
        except BudgetExceeded:
            return "UNRESOLVED", "MODEL_CALL_BUDGET_EXHAUSTED", "Model call budget exhausted."
        except ModelCallFailed as exc:
            if exc.code == "LLM_CASE_DEADLINE":
                return "UNRESOLVED", "REPAIR_DEADLINE", "Repair deadline reached."
            if exc.code != "INVALID_MODEL_OUTPUT":
                audit.append("agent_error", {"role": role, "code": exc.code})
                return "UNRESOLVED", "MODEL_FAILED", f"Model call failed ({exc.code})."
            feedback = "INVALID_PROPOSAL: follow the response schema"
        except ValidationError:
            feedback = "INVALID_PROPOSAL: follow the response schema"
        else:
            feedback = None
            query = None
            read_request = None
            if isinstance(proposal, SynthesisProposal):
                action = proposal.action
                if isinstance(action, NoCandidate):
                    return "UNRESOLVED", "SYNTHESIS_UNRESOLVED", action.reason
                if isinstance(action, InspectEvidence):
                    query = action.query
                elif isinstance(action, (ReadDevice, ReadNetworkDevice)):
                    read_request = action.request
                else:
                    feedback = _candidate_error(action, devices, handoff.delivered_refs)
                    if unknown := set(action.evidence_refs) - handoff.delivered_refs:
                        rejection_details["invalid_refs"] = sorted(unknown)
                    signature = _change_signature(action)
                    cited = set(action.evidence_refs)
                    prior_refs = revision_refs.get(signature)
                    if feedback is None and prior_refs is not None and not cited - prior_refs:
                        feedback = (
                            "REPEATED_CANDIDATE: revise the changes or cite additional evidence "
                            "that addresses the review"
                        )
                    if feedback is None:
                        audit.append("candidate", action.model_dump(mode="json"))
                        revision_refs.setdefault(signature, set()).update(cited)
                        candidate, role, no_progress = action, RAA, 0
                        continue
            else:
                assert candidate is not None
                statements = (
                    *proposal.effects, *proposal.issues, *proposal.additional_requirements,
                )
                cited_refs = {ref for item in statements for ref in item.evidence_refs}
                if invalid_refs := sorted(cited_refs - handoff.delivered_refs):
                    rejection_details = {
                        "invalid_refs": list[JsonValue](invalid_refs),
                        "allowed_refs": list[JsonValue](sorted(handoff.delivered_refs)),
                    }
                    feedback = (
                        "INVALID_EVIDENCE_REF: replace or remove the invalid references. "
                        "Use exact evidence IDs from allowed_refs. " + dumps(rejection_details)
                    )
                else:
                    feedback = _analysis_error(proposal, candidate)
                if feedback is None:
                    assessment = proposal.assessment
                    analysis = {
                        **proposal.model_dump(mode="json"),
                        "method": (
                            "READ_ONLY_OBSERVATIONS_AND_CONFIGURATION_SEMANTICS"
                            if any(
                                item.get("acquisition") == "REPAIR_DEVICE_READ" for item in history
                            )
                            else "HISTORICAL_EVIDENCE_AND_CONFIGURATION_SEMANTICS"
                        ),
                    }
                    audit.append("analysis", analysis, pinned_revision=pinned_revision)
                    if assessment is Assessment.ACCEPTABLE:
                        return "ADVISORY", "ANALYSIS_ACCEPTABLE", proposal.summary
                    if assessment in {Assessment.UNRESOLVED, Assessment.REDIAGNOSE}:
                        return "UNRESOLVED", assessment.value, proposal.summary
                    if assessment is Assessment.NEEDS_REVISION:
                        if pinned_revision >= limits.candidate_revisions:
                            return "UNRESOLVED", "CANDIDATE_REVISION_LIMIT", proposal.summary
                        audit.append("revision_requested", {"summary": proposal.summary})
                        reviewer_feedback, role, no_progress = analysis, RSA, 0
                        continue
                    query = proposal.evidence_query
                    read_request = proposal.read_request
                    if query is None and read_request is None:
                        return "UNRESOLVED", "HISTORICAL_EVIDENCE_GAP", proposal.summary

            if read_request is not None:
                if reader is None:
                    feedback = "REPAIR_READ_DISABLED: use archived evidence or report the gap"
                else:
                    acquisition = await reader.read(read_request, role)
                    origin = acquisition.observation
                    audit.append("network_read", {
                        "role": role, "request": read_request.model_dump(mode="json"),
                        "code": acquisition.code,
                        "observation_ref": origin.observation_id if origin else None,
                        "observed_config_epoch": (
                            origin.payload.get("config_epoch") if origin else None
                        ),
                        "evidence_refs": [record.evidence_id for record in acquisition.records],
                        **({"existing_evidence_refs": list[JsonValue](acquisition.existing_refs)}
                           if acquisition.code == "REPAIR_READ_ALREADY_REQUESTED" else {}),
                    }, persist=acquisition.persist)
                    delivered = False
                    if origin is not None:
                        for record in acquisition.records[:8]:
                            handoff.materials[record.evidence_id] = (record, origin)
                            item, progress = handoff.inspect(EvidenceQuery(
                                evidence_ref=record.evidence_id,
                            ))
                            if progress:
                                item["acquisition"] = "REPAIR_DEVICE_READ"
                                item["baseline_epoch_matches"] = (
                                    record.version.config_epoch == handoff.result.config_epoch
                                )
                                history.append(item)
                                delivered = True
                    if delivered:
                        no_progress = 0
                        continue
                    feedback = (
                        f"{acquisition.code}: no additional readable evidence was delivered; "
                        "use available evidence, try a different authorized read, or report the gap"
                    )
                    request_identity = read_request.model_dump(mode="json")
                    request_identity["device"] = read_request.device.upper()
                    next_step = (
                        "Submit a revised CANDIDATE if the evidence supports a change."
                        if role == RSA else "Reassess the fixed candidate if evidence suffices."
                    )
                    if acquisition.code == "REPAIR_READ_ALREADY_REQUESTED":
                        existing = [
                            ref for ref in acquisition.existing_refs
                            if ref in handoff.delivered_refs
                        ]
                        rejection_details = {
                            "already_requested": request_identity,
                            "existing_evidence_refs": list[JsonValue](existing),
                        }
                        feedback = (
                            "REPAIR_READ_ALREADY_REQUESTED: Do not request this read again. "
                            + dumps(rejection_details)
                            + ". Use the listed evidence or request a different authorized read "
                            "that resolves the missing fact. " + next_step
                            + " Otherwise return UNRESOLVED."
                        )
                    elif acquisition.code == "REPAIR_READ_COMMAND_DENIED":
                        denied_requests[dumps(request_identity, sort_keys=True)] = request_identity
                        rejection_details = {"denied_request": request_identity}
                        feedback = (
                            "REPAIR_READ_COMMAND_DENIED: This read is unavailable for this run. "
                            "Do not retry this request. " + dumps(rejection_details) + ". "
                            "Use available evidence or a different authorized read from "
                            "device_reads.command_examples and device_reads.readable_devices. "
                            + next_step
                            + " If required evidence remains unavailable, return UNRESOLVED."
                        )

            if query is not None:
                material, progress = handoff.inspect(query)
                recorded = evidence_record(material)
                already_delivered = not progress and (
                    "raw_window" in material or (query.byte_offset is None and "fact" in material)
                )
                audit.append("evidence_lookup", {
                    "role": role, "query": query.model_dump(mode="json"),
                    "material": recorded, "new_material": progress,
                    "already_delivered": already_delivered,
                })
                if progress:
                    history.append(material)
                    no_progress = 0
                    continue
                if already_delivered:
                    location = (
                        f" bytes [{window['start_byte']}, {window['end_byte']})"
                        if isinstance(window := recorded.get("raw_window"), dict) else ""
                    )
                    feedback = (
                        f"HISTORICAL_EVIDENCE_ALREADY_DELIVERED: {query.evidence_ref}{location}. "
                        "Use the existing material in relevant_evidence or "
                        "additional_historical_evidence. Request a different window only if needed."
                    )
                    if reader is not None:
                        feedback += " Use a device read if the missing observation is not archived."
                elif role == RAA:
                    return (
                        "UNRESOLVED", "HISTORICAL_EVIDENCE_GAP",
                        "The archived query supplied no new evidence for the current analysis.",
                    )
                else:
                    feedback = (
                        "NO_NEW_HISTORICAL_EVIDENCE: use material already delivered or abstain"
                    )

        no_progress += 1
        audit.append("proposal_rejected", {"role": role, "feedback": feedback, **rejection_details})

    return "UNRESOLVED", "NO_PROGRESS", "Consecutive proposals made no progress."


async def run_repair(
    store: SQLiteDomainStore,
    task: RepairTask,
    model_factory: Callable[[RepairAudit, AgentRoleRegistry], StructuredModel],
    *,
    limits: RepairLimits | None = None,
    allow_raw_output: bool = True,
    connect_reader: Callable[[], Awaitable[DiagnosisSession]] | None = None,
    read_commands: tuple[str, ...] = (),
) -> dict[str, JsonValue]:
    limits = limits or RepairLimits()
    handoff = load_handoff(store, task.case_id, allow_raw_output=allow_raw_output)
    roles = AgentRoleRegistry.from_package(subdirectory="repair")
    budget = BudgetLedger({
        BudgetResource.LLM_CALL: limits.model_calls,
        BudgetResource.NETWORK_READ: limits.network_reads if connect_reader is not None else 0,
    })
    devices = frozenset(device.upper() for device in task.change_devices)
    operator: dict[str, JsonValue] = {
        "goal": task.goal, "change_devices": list[JsonValue](sorted(devices)),
        "known_requirements": list(task.known_requirements),
    }
    run_id = f"repair:{uuid4().hex}"
    preconditions = handoff.context.get("diagnosis_recorded_preconditions")
    with store.transaction() as tx:
        tx.create_repair_run(run_id, task.case_id, handoff.case.revision, {
            "operator": operator,
            "citable_evidence_refs": sorted(handoff.delivered_refs),
            "started_at": datetime.now(UTC).isoformat(),
            "limits": limits.model_dump(mode="json"),
            "baseline": handoff.context["baseline"],
            "knowledge_gaps": handoff.context["knowledge_gaps"],
            **({"diagnosis_recorded_preconditions": preconditions} if preconditions else {}),
            "initial_evidence": [
                evidence_record(row)
                for row in cast(list[dict[str, JsonValue]], handoff.context["relevant_evidence"])
            ],
            "graph_terminal_sequence": (
                graph.get("terminal_sequence")
                if isinstance(graph := handoff.context["explanation_graph"], dict) else None
            ),
        })
    audit = RepairAudit(store, task.case_id, run_id)
    epoch = handoff.result.config_epoch or ""
    lab_name = epoch.split(":", 2)[1] if epoch.startswith("clab:") else None
    deadline = monotonic() + limits.seconds
    model = MeteredStructuredModel(model_factory(audit, roles), budget, deadline, lab_name)
    reader = (
        RepairReader(handoff, connect_reader, budget, deadline, run_id)
        if connect_reader is not None else None
    )
    status, reason, summary = await _run_loop(
        audit, model, roles, handoff, operator, devices, limits, reader, read_commands,
    )
    audit.append("stopped", {
        "status": status,
        "reason": reason,
        "summary": summary,
        "model_calls_used": budget.used.get(BudgetResource.LLM_CALL, 0),
        "candidate_revisions": audit.candidate_revision,
        "baseline_freshness": "HISTORICAL_ONLY",
        "mode": "ADVISORY_ONLY",
        "candidate_applied": False,
        "formal_verification": False,
        **({
            "evidence_mode": "ARCHIVE_AND_DEVICE_READS",
            "network_reads_used": budget.used.get(BudgetResource.NETWORK_READ, 0),
        } if reader is not None else {}),
    })
    return read_repair_run(store, run_id)
