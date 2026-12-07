"""Project the case and model-visible diagnosis context."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from time import monotonic

from pydantic import JsonValue

from anthill.case.context_pack import _epoch_match, build_context_pack
from anthill.case.evidence_access import EvidenceAccess, topology_source_lookup
from anthill.case.interpretation import scoping_task_limits
from anthill.case.orchestration.decision_admission import (
    evidence_version,
    mechanism_binding_current,
)
from anthill.case.orchestration.epistemic_state import (
    topology_citation_pins,
    project_hypothesis_basis,
)
from anthill.case.orchestration.explanation_graph import (
    build_decision_input,
    build_explanation_graph,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.verification_host import (
    VerificationHost,
)
from anthill.case.orchestration.report_admission import (
    applicable_reports, delivered_report_refs, hypothesis_report_pin, proven_support, report_wire,
)
from anthill.case.references import ReferenceIssue, resolve_assessment
from anthill.case.orchestration.cognition import cognition_view, evidence_pin, topology_ref, topology_version
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context import ContextBlockReason, ContextNeedStatus
from anthill.contracts.context_pack import (
    CandidateInterpretationView,
    CapabilitySummary,
    ContextPack,
    ContextPackFocus,
    CriticalUnknownStateSummary,
    EpistemicStateSummary,
    EpochMatch,
    QuestionInvestigationResult,
)
from anthill.contracts.enums import (
    BudgetResource,
    DiagnosisDecision,
    ObservationStatus,
    TruthValue,
)
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.explanation import DiagnosisDecisionInput, ExplanationGraphSummary
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentRecord,
    GoalAssessment,
    VerificationAssignment,
)
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.paths import PathGoal, PathResult
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT
from anthill.diagnosis.agents.native_tools import compact_schema
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import (
    ScopingGoal,
    ScopingResult,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.knowledge.skills import SkillSessionState
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.topology_query import TopologySelection, select_topology
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS


def _approved_turn_detail_evidence_ids(
    approved_turn: DiagnosisTurn | EpistemicStateSummary | None,
    pairs: tuple[tuple[AtomicClaim, VerificationFinding], ...],
) -> tuple[str, ...]:
    """Select detail IDs from Findings cited by accepted hypotheses."""
    if approved_turn is None:
        return ()
    by_finding = {finding.finding_id: finding for _, finding in pairs}
    declared = {
        evidence_ref
        for hypothesis in approved_turn.hypotheses
        for binding in (*hypothesis.supports, *hypothesis.conflicts)
        for finding_ref in binding.basis_ids
        if finding_ref in by_finding
        for evidence_ref in by_finding[finding_ref].evidence_refs
    }
    return tuple(sorted(declared))


@dataclass
class ScopingContext:
    result: ScopingResult | None = None
    history: list[ScopingResult] = dataclass_field(default_factory=list)


@dataclass
class DiagnosisContextProjector:
    session: DiagnosisSession
    scoping: ScopingContext
    progress: ProgressAndStallTracker
    probe_gw: GatekeepingReadGateway
    general_knowledge: tuple[str, ...] = ()
    general_scoping: ScopingResult | None = None
    general_questions: list[JsonValue] = dataclass_field(default_factory=list)
    general_question_result: QuestionInvestigationResult | None = None
    model_snapshot: tuple[int, int, str] | None = None
    model_context: ContextPack | None = None

    def topology_sources(
        self, permitted: Callable[[ObservationRecord], bool] | None, role_access: EvidenceAccess | None,
    ) -> Callable[[str], str | None] | None:
        session = self.session
        access = session.access if permitted is None else role_access
        if access is not None:
            return access.topology_sources()
        if session.store is None:
            return None
        return topology_source_lookup(
            session.store, session.case, session.trace, session.epochs,
            allow_text=session.allow_model_raw_output and permitted is None,
            scan_limit=session.budget.limits.get(BudgetResource.ARCHIVE_SCAN_BYTES, MAX_CAPTURE_BYTES),
            permits_observation=permitted or session.permits_relation_source,
        )

    def structural_projection(
        self,
        *,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        role_access: EvidenceAccess | None = None,
        devices: frozenset[str] | None = None,
        raw_material: Callable[[str], str | None] | None = None,
    ) -> TopologySelection:
        session = self.session
        inventories = ()
        if session.store is not None:
            with session.store.transaction(write=False) as tx:
                inventories = tx.inventories(session.case.case_id)
        return select_topology(
            topology=session.network_context,
            observations=session.committed_observations,
            ledger=session.ledger,
            epochs=session.epochs,
            capabilities=session.capabilities,
            inventories=inventories,
            permits=permitted or session.permits_relation_source,
            devices=devices if devices is not None else frozenset(
                name for name in session.scope.observation_targets if session.case.task.can_read(name)
            ),
            invalidations=session.ledger.invalidations,
            raw_material=raw_material or self.topology_sources(permitted, role_access),
        )

    def read_relation_projection(self) -> TopologySelection:
        session = self.session
        return self.structural_projection(
            devices=frozenset(device for device in session.scope.observation_targets if session.case.task.can_read(device)),
        )

    def query_path(
        self,
        requested: PathGoal | None,
        *,
        goal: PathGoal | None,
        seconds: float,
    ) -> PathResult:
        session = self.session
        if goal is not None and requested is not None and requested != goal:
            raise ContractViolation("PATH_GOAL_OUTSIDE_DELEGATION")
        selected = goal or requested
        if selected is None:
            selected = next(
                (
                    result.goal.path_goal
                    for result in reversed(self.scoping.history)
                    if result.goal.path_goal is not None
                ),
                None,
            )
        if selected is None:
            raise ContractViolation("PATH_GOAL_REQUIRED")
        deadline = monotonic() + max(0, seconds)
        projection = self.read_relation_projection()
        return reconstruct_path(
            selected,
            projection,
            self.current_path_evidence,
            deadline=deadline,
        ).model_copy(update={"case_revision": session.case.revision})

    def current_path_evidence(self, ref: str) -> EvidenceRecord | None:
        session = self.session
        record = session.ledger.get(ref)
        return record if record is not None and not session.ledger.invalidations(ref) else None

    def assessment_records(
        self,
        sources: Iterable[tuple[VerificationHost, VerificationAssignment]],
    ) -> tuple[dict[str, AssessmentRecord], dict[str, GoalAssessment]]:
        records: dict[str, AssessmentRecord] = {}
        outcomes: dict[str, GoalAssessment] = {}
        for source_host, source_assignment in sources:
            if (outcome := source_host.assessment_projection(source_assignment)) is None:
                continue
            outcomes[outcome.goal_id] = outcome
            applicable = set(outcome.applicable_assessment_refs)
            rows = {}
            for row in source_host.current_assessments(source_assignment):
                try:
                    resolve_assessment(
                        self.session.case.case_id, "assessment_refs", row.assessment_id, row,
                        permitted=row.assignment_ref == source_assignment.assignment_ref,
                        applicable=row.assessment_id in applicable,
                    )
                except ReferenceIssue:
                    continue
                rows[row.premise_id] = row
            while True:
                available = {
                    ref: row
                    for ref, row in rows.items()
                    if set(row.proposal.requires_premise_refs) <= rows.keys()
                }
                if available.keys() == rows.keys():
                    break
                rows = available
            records.update((row.assessment_id, row) for row in rows.values())
        return records, outcomes

    def reasoning_graph(
        self,
        context: ContextPack | None = None,
        *,
        refs: Collection[str] = (),
        assignment: VerificationAssignment | None = None,
        host: VerificationHost | None = None,
        material: Sequence[EvidenceRecord] | None = None,
        visible_spans: Sequence[EvidenceSpan] | None = None,
        visible_findings: Sequence[VerificationFinding] | None = None,
    ) -> ExplanationGraphSummary:
        session = self.session
        sources = list(session.completed_assessments.values())
        if assignment is not None and host is not None:
            sources.append((host, assignment))
        records, outcomes = self.assessment_records(sources)
        if context is not None:
            evidence = {
                row.evidence_id: row for row in context.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH
            }
            # A REPORT's provenance can extend beyond the default Evidence summary.
            # It does not deliver the underlying Evidence for direct citation.
            if assignment is None and session.access is not None:
                grounding_refs = {ref for row in records.values() for ref in row.proposal.evidence_refs}
                for ref in grounding_refs - evidence.keys():
                    try:
                        record = session.resolve_general_evidence(
                            ref, "report.evidence_refs", require_delivery=False,
                        )
                    except ReferenceIssue:
                        continue
                    evidence[ref] = record
            spans = {row.span_id: row for row in context.retained_spans}
            findings = {
                row.finding.finding_id: row.finding for row in context.finding_summary
                if row.epoch_match is EpochMatch.MATCH and not row.unavailable_evidence_refs
            }
            hypotheses = {row.ref: row for row in context.epistemic_state.hypotheses}
        else:
            if assignment is not None and (
                material is None or visible_spans is None or visible_findings is None
            ):
                raise ValueError("Assignment graph requires authorized material")
            if material is None:
                observations = {
                    row.observation_id for row in session.committed_observations
                    if session.permits_relation_source(row)
                }
                material = tuple(
                    row for row in session.ledger.active_for_case(session.case.case_id)
                    if row.observation_id in observations
                )
            evidence = {
                row.evidence_id: row for row in material
                if _epoch_match(row.version, session.epochs) is not EpochMatch.MISMATCH
            }
            if visible_spans is None:
                visible_spans = session.access.spans() if session.access else ()
            spans = {row.span_id: row for row in visible_spans}
            if visible_findings is None:
                visible_findings = tuple(finding for _, finding in session.current_pairs())
            findings = {
                row.finding_id: row for row in visible_findings
                if _epoch_match(row.evaluation, session.epochs) is EpochMatch.MATCH
                and set(row.evidence_refs) <= evidence.keys()
            }
            hypotheses = {
                row.ref: row for row in self.current_epistemic().hypotheses
                if assignment is None or row.ref in assignment.goal.hypothesis_refs
            }
        bound = {target.goal.goal_id: target.goal.hypothesis_refs for _, target in sources}
        assignments = {target.assignment_ref: target for _, target in sources}
        permitted = {
            ref: row
            for ref, row in records.items()
            if (
                assignment is None
                or row.assignment_ref == assignment.assignment_ref
            )
            and set(row.proposal.evidence_refs) <= evidence.keys()
            and (set(row.grounding_span_refs) | set(row.proposal.span_refs)) <= spans.keys()
            and set(row.proposal.finding_refs) <= findings.keys()
        }
        visible_material = evidence.keys() | spans.keys() | findings.keys()
        cognition = {}
        for source_host, source_assignment in sources:
            if assignment is not None and assignment.assignment_ref != source_assignment.assignment_ref:
                continue
            history = source_host.cognition(source_assignment)
            retired = {row.supersedes for row in history if row.supersedes}
            for row in history:
                if (
                    not row.withdrawn and row.ref not in retired
                    and set(row.field_basis_refs) <= visible_material
                ):
                    cognition[row.ref] = row
        while incomplete := {
            ref for ref, row in cognition.items()
            if not set(row.basis_refs) <= visible_material | cognition.keys() | permitted.keys()
        }:
            for ref in incomplete:
                del cognition[ref]
        premises = {
            (row.assignment_ref, row.premise_id): row.assessment_id for row in permitted.values()
        }
        selected = {}
        for ref, row in reversed(tuple(permitted.items())):
            if (
                refs
                and ref not in refs
                and row.goal_id not in refs
                and not set(bound.get(row.goal_id, ())).intersection(refs)
            ):
                continue
            closure = {ref: row}
            pending = [row]
            valid = True
            while pending and valid:
                current_row = pending.pop()
                if current_row.argument:
                    for depends in set(current_row.argument.basis_refs) & permitted.keys():
                        if depends not in closure:
                            closure[depends] = permitted[depends]
                            pending.append(permitted[depends])
                for premise in current_row.proposal.requires_premise_refs:
                    depends = premises.get((current_row.assignment_ref, premise))
                    if depends is None:
                        valid = False
                        break
                    if depends not in closure:
                        closure[depends] = permitted[depends]
                        pending.append(permitted[depends])
            if valid and len(selected.keys() | closure.keys()) <= 8:
                selected.update(closure)
        selected_goals = {row.goal_id for row in selected.values()}
        interpretations = {}
        conflict_refs = {
            row.argument.premise_conflict.invalidated_ref
            for row in selected.values()
            if row.argument and row.argument.premise_conflict
        }
        claim_subjects = {
            row.argument.subject_ref for row in selected.values()
            if row.argument and row.argument.subject_revision is not None
        }
        if (refs or conflict_refs or claim_subjects) and assignment is None:
            current = self.current_epistemic()
            eligible = {row.ref for row in current.interpretations}
            interpretations = {
                row["ref"]: row for row in session.epistemic.interpretations()
                if row["ref"] in eligible and set(row["evidence_refs"]) <= evidence.keys()
                and set(row["span_refs"]) <= spans.keys()
            }
            pending = list((set(refs) | conflict_refs | claim_subjects) & interpretations.keys())
            pending.extend(ref for key in refs if key in hypotheses for ref in hypotheses[key].interpretation_refs)
            relevant = set()
            while pending:
                ref = pending.pop()
                if ref not in interpretations or ref in relevant:
                    continue
                relevant.add(ref)
                pending.extend(interpretations[ref]["depends_on_interpretations"])
            interpretations = {ref: row for ref, row in interpretations.items() if ref in relevant}
            while incomplete := {
                ref for ref, row in interpretations.items()
                if not set(row["depends_on_interpretations"]) <= interpretations.keys()
            }:
                for ref in incomplete:
                    del interpretations[ref]
        own_goal = assignment.goal if assignment is not None else None
        goal_refs = selected_goals | ({own_goal.goal_id} if own_goal is not None else set())
        eligible_refs = (
            hypotheses.keys() | goal_refs | selected.keys() | interpretations.keys() | cognition.keys()
        )
        if refs and not set(refs) <= eligible_refs:
            raise ContractViolation("REASONING_REF_NOT_CURRENT_OR_VISIBLE")
        hypothesis_refs = {
            ref for goal_id in selected_goals for ref in bound.get(goal_id, ())
        } | set(refs) | {
            href for row in interpretations.values() for href in row["hypothesis_refs"]
        }
        if assignment:
            hypothesis_refs.update(assignment.goal.hypothesis_refs)
        else:
            # Include explicitly declared competitors for the visible GDA hypotheses.
            # HVA remains scoped to its delegated hypotheses.
            selected_refs = set(hypothesis_refs)
            hypothesis_refs.update(
                other
                for ref, row in hypotheses.items()
                for rival in row.alternative_to
                for other in (
                    (rival,) if ref in selected_refs else (ref,) if rival in selected_refs else ()
                )
                if other in hypotheses
            )
        selected_hypotheses = [
            row.model_dump(mode="json") for ref, row in hypotheses.items() if ref in hypothesis_refs
        ][:8]
        projected_goals = []
        for ref in sorted(selected_goals):
            outcome = outcomes[ref]
            goal = assignments[outcome.assignment_ref].goal
            view = outcome.model_dump(
                mode="json",
                include={
                    "goal_id",
                    "assignment_ref",
                    "diagnosis_revision",
                    "statement",
                    "status",
                    "applicable_assessment_refs",
                    "basis_assessment_refs",
                },
            )
            view["applicable_assessment_refs"] = sorted(
                set(outcome.applicable_assessment_refs) & selected.keys()
            )
            view["basis_assessment_refs"] = sorted(
                set(outcome.basis_assessment_refs) & selected.keys()
            )
            if not view["basis_assessment_refs"]:
                view["status"] = None
            if (
                assignment is not None
                and not view["basis_assessment_refs"]
                and ref != assignment.goal.goal_id
            ):
                view["statement"] = "Earlier investigation"
            projected_goals.append(
                {
                    "assessment": view,
                    "hypothesis_refs": [h for h in bound.get(ref, ()) if h in hypotheses],
                    "binding_current": all(
                        h in hypotheses and (
                            mechanism_binding_current(hypotheses[h], revision)
                            if goal.mechanism_subject == h else hypotheses[h].last_revision == revision
                        )
                        for h, revision in session.hypothesis_bindings.get(
                            outcome.assignment_ref, ()
                        )
                    ),
                }
            )
        if own_goal is not None and own_goal.goal_id not in selected_goals:
            projected_goals.append({
                "assessment": {
                    "goal_id": own_goal.goal_id, "statement": own_goal.question, "status": None,
                    "assignment_ref": assignment.assignment_ref,
                    "diagnosis_revision": own_goal.diagnosis_revision,
                    "applicable_assessment_refs": [],
                    "basis_assessment_refs": [],
                },
                "hypothesis_refs": list(own_goal.hypothesis_refs),
                "binding_current": True,
            })
        cited = {
            ref
            for row in selected.values()
            for ref in (
                *row.proposal.evidence_refs,
                *row.proposal.finding_refs,
                *row.proposal.span_refs,
                *row.grounding_span_refs,
            )
        } | {
            ref
            for row in selected_hypotheses
            for ref in (
                *row["evidence_refs"],
                *row["span_refs"],
                *row["basis_refs"],
                *(
                    ref
                    for binding in (*row["supports"], *row["conflicts"])
                    for ref in binding["basis_ids"]
                ),
            )
        }
        cited.update(
            source for row in interpretations.values() for source in (*row["evidence_refs"], *row["span_refs"])
        )
        cited.update(ref for row in cognition.values() for ref in row.field_basis_refs)
        cited.update(
            basis
            for ref, row in findings.items()
            if ref in cited
            for basis in row.evidence_refs
        )
        graph_revision = max((
            0,
            *(row["last_revision"] for row in selected_hypotheses),
            *(row.case_revision for row in selected.values()),
            *(row["revision"] for row in interpretations.values()),
        ))
        return build_explanation_graph(
            case_id=session.case.case_id,
            revision=graph_revision,
            evidence_version=evidence_version(
                session.epochs,
                (row for ref in sorted(cited & evidence.keys())
                 if (row := session.ledger.get(ref)) is not None),
            ),
            hypotheses=selected_hypotheses,
            symptoms=session.case.task.goal.symptoms,
            critical_unknowns=[],
            evidence=[
                {
                    "evidence_id": ref,
                    "observation_id": row.observation_id,
                    "subject_key": row.subject_key,
                }
                for ref, row in evidence.items()
                if ref in cited
            ],
            spans=[row.model_dump(mode="json") for ref, row in spans.items() if ref in cited],
            findings=[
                row.model_dump(mode="json") | {"epoch_match": "MATCH"}
                for ref, row in findings.items()
                if ref in cited
            ],
            interpretations=interpretations.values(),
            assessment_records=(row for ref, row in records.items() if ref in selected),
            verification_cognition=cognition.values(),
            open_assessments=projected_goals,
        )

    def shared_claim_material(self, context: ContextPack) -> dict[str, tuple[str, ...]]:
        session = self.session
        records, _ = self.assessment_records(session.completed_assessments.values())
        graph = self.reasoning_graph(context)
        eligible = {node.id for node in graph.nodes if node.kind == "assessment_record"}
        # Explicit lookups may have selected a different bounded neighborhood.
        for ref in session.delivered_claims - eligible:
            if ref in records:
                try:
                    selected = self.reasoning_graph(context, refs=(ref,))
                except ContractViolation:
                    continue
                eligible.update(
                    node.id for node in selected.nodes if node.kind == "assessment_record"
                )
        spans = {row.span_id: row.observation_id for row in context.retained_spans}
        evidence_by_source: dict[str, list[str]] = {}
        for row in context.evidence_summary:
            if (
                row.active
                and row.epoch_match is not EpochMatch.MISMATCH
                and row.fact.get("kind") == "raw_cli"
            ):
                evidence_by_source.setdefault(row.observation_id, []).append(row.evidence_id)
        findings = {
            row.finding.finding_id: row.finding.evidence_refs for row in context.finding_summary
        }
        premise_records = {(row.assignment_ref, row.premise_id): row for row in records.values()}
        material = {}
        for ref in sorted(eligible):
            row = records[ref]
            if row.proposal.assessment == "UNDETERMINED":
                continue
            basis = set()
            pending = [row]
            seen = set()
            while pending:
                source = pending.pop()
                if source.assessment_id in seen:
                    continue
                seen.add(source.assessment_id)
                proposal = source.proposal
                basis.update(proposal.evidence_refs)
                for finding in proposal.finding_refs:
                    basis.update(findings.get(finding, ()))
                for span in (*proposal.span_refs, *source.grounding_span_refs):
                    basis.add(span)
                    basis.update(evidence_by_source.get(spans.get(span, ""), ()))
                pending.extend(
                    premise_records[(source.assignment_ref, premise)]
                    for premise in proposal.requires_premise_refs
                )
            if basis:
                material[ref] = tuple(sorted(basis))
        return material

    def current_claim_evidence(
        self, claim_material: Mapping[str, tuple[str, ...]], *, strict_epochs: bool = False,
    ) -> set[str]:
        session = self.session
        refs = {
            ref for claim in claim_material.keys() & session.delivered_claims
            for ref in claim_material[claim]
        }
        current = set()
        for ref in refs:
            try:
                session.resolve_general_evidence(
                    ref, "report.evidence_refs", require_delivery=False, strict_epochs=strict_epochs,
                )
            except ReferenceIssue:
                continue
            current.add(ref)
        return current

    def interpretation_source_is_current(self, ref: str) -> bool:
        session = self.session
        if not self.question_basis_is_current(ref, frozenset(), verify_span=True):
            return False
        row = session.ledger.get(ref)
        if row is None:
            return ref.startswith("span:")
        return any(
            source.observation_id == row.observation_id and session.scope.observes(source.device)
            for source in session.committed_observations
        ) and (
            row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
            or session.access is not None and session.access.projection_is_current(row)
        )

    def current_epistemic(self) -> EpistemicStateSummary:
        session = self.session
        applicable_findings = frozenset(
            finding.finding_id
            for _, finding in session.current_pairs()
            if finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
        )
        summary = session.epistemic.summary(
            current_answer_basis=lambda ref: self.question_basis_is_current(
                ref, applicable_findings, verify_span=True,
            ),
        )
        valid_evidence = {
            item.evidence_id
            for item in session.ledger.active_for_case(session.case.case_id)
            if not any(
                expected and observed and expected != observed
                for expected, observed in (
                    (session.epochs.config_epoch, item.version.config_epoch),
                    (session.epochs.state_epoch, item.version.state_epoch),
                )
            )
        }
        valid_findings = {
            finding.finding_id
            for _, finding in session.current_pairs()
            if set(finding.evidence_refs) <= valid_evidence
        }
        current_claims, _ = self.assessment_records(session.completed_assessments.values())
        interpretations = {
            row["ref"]: row for row in session.epistemic.interpretations()
            if session.epistemic.interpretation_is_current(
                row["ref"], row["revision"], self.interpretation_source_is_current,
            )
        }
        structure = self.structural_projection().citation_basis() if session.network_context.nodes else {}
        pins_by_hypothesis = topology_citation_pins(session.trace.events)
        cognition_status = {
            node["ref"]: node["status"]
            for node in (self.cognition_graph(bounded=False) or {})["nodes"]
            if node["kind"] == "hypothesis" and node["ref"] in session.epistemic.hypothesis_evaluation_basis
        } if session.epistemic.hypothesis_evaluation_basis else {}
        hypotheses = []
        for row in summary.hypotheses:
            if cognition_status.get(row.ref) == "UNASSESSED":
                row = row.model_copy(update={"evidence_assessment": None})
            pins = dict(session.epistemic._hypotheses[row.ref].current.interpretation_revisions)
            hypotheses.append(project_hypothesis_basis(
                row,
                lambda ref, pins=pins: (
                    ref in current_claims
                    or ref in valid_findings
                    or ref in valid_evidence
                    or (ref in structure
                        and structure[ref] == pins_by_hypothesis.get(row.ref, {}).get(ref))
                    or (ref in interpretations and pins.get(ref) == interpretations[ref]["revision"])
                    or (ref.startswith("span:") and session.access is not None
                        and session.access.assessment_span_source(ref) is not None)
                ),
            ))
        return summary.model_copy(update={
            "hypotheses": tuple(hypotheses),
            "interpretations": tuple(CandidateInterpretationView(
                ref=row["ref"],
                statement=row["claim_text"],
                basis_refs=(*row["evidence_refs"], *row["span_refs"], *row["depends_on_interpretations"]),
                hypothesis_refs=row["hypothesis_refs"],
                relation_to_hypothesis=row["relation_to_hypothesis"],
                target_objects=row["target_objects"],
                knowledge_refs=row["knowledge_refs"],
                unresolved_preconditions=row["unresolved_preconditions"],
                supersedes_ref=row.get("supersedes_ref"),
            ) for row in interpretations.values()),
        })

    def current_direct_assessment(self, ref: str) -> bool:
        session = self.session
        binding = session.delivered_direct_assessments.get(ref)
        if binding is None or (completed := session.completed_assessments.get(binding[0])) is None:
            return False
        host, assignment = completed
        assessment = host.assessment_projection(assignment)
        return (
            assessment is not None
            and assessment.status in {"SUPPORTED", "REFUTED"}
            and ref in assessment.basis_assessment_refs
        )

    def direct_answer_basis(
        self,
        question: CriticalUnknownStateSummary | None,
        refs: tuple[str, ...],
    ) -> tuple[str, set[str]] | None:
        session = self.session
        if question is None:
            return None
        for assessment_ref, (goal_id, question_id) in session.delivered_direct_assessments.items():
            if question.question_id != question_id:
                continue
            assignment = session.completed_assessments[goal_id][1]
            if question.question.strip() != assignment.goal.question.strip():
                continue
            report = session.completed_reports[goal_id]
            row = next(
                row for row in report.accepted_assessments if row.assessment_id == assessment_ref
            )
            sources = {
                *row.proposal.span_refs,
                *row.proposal.finding_refs,
                *row.proposal.evidence_refs,
            }
            if (
                assessment_ref in refs or (sources and sources <= set(refs))
            ) and self.current_direct_assessment(assessment_ref):
                return assessment_ref, sources | {assessment_ref}
        return None

    def question_basis_is_current(
        self,
        ref: str,
        finding_refs: frozenset[str],
        *,
        verify_span: bool = False,
    ) -> bool:
        session = self.session
        if ref in finding_refs:
            return True
        if ref.startswith("assess:"):
            return self.current_direct_assessment(ref)
        if ref.startswith("receipt:"):
            return session.access is not None and bool(
                session.access.delivered_answer_receipts(ref, verify_archive=verify_span)
            )
        if ref.startswith("span:"):
            if session.access is None or not session.access.delivered_span(ref, substantive=True):
                return False
            return not verify_span or session.access.assessment_span_source(ref) is not None
        row = session.ledger.get(ref)
        if row is None or ref not in session.active_evidence_ids():
            return False
        if any(
            expected is not None and getattr(row.version, key) != expected
            for key, expected in session.epochs.model_dump().items()
        ):
            return False
        return any(
            source.observation_id == row.observation_id
            and source.status is ObservationStatus.SUCCEEDED
            and not source.truncated
            and session.permits_general_source(source)
            for source in session.committed_observations
        )

    def supervisor_pack(self) -> ContextPack:
        context = self.pack()
        return context.model_copy(
            update={
                "reasoning_graph": (
                    self.reasoning_graph(context) if self.session.completed_assessments else None
                ),
                "cognition_graph": self.cognition_graph(),
            }
        )

    def cognition_material(self, ref: str, field: str, *, delivered: bool = False) -> str:
        session = self.session
        if topology_ref(ref):
            basis = self.structural_projection().citation_basis().get(ref)
            if basis is None or delivered and session.delivered_structure.get(ref) != basis:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
            return topology_version(basis)
        if ref.startswith("receipt:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
            if delivered and not session.access.confirmed_stdout_receipt(ref):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "NOT_DELIVERED", field, ref)
            observation = session.access.topology_raw_observation(ref)
            if observation is None or not any(
                row.observation_id == observation and session.permits_general_source(row)
                for row in session.committed_observations
            ):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
            return ref
        if ref.startswith("span:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            _, source = session.access.resolve_span(ref, field, delivered=delivered)
            if not session.permits_general_source(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            return ref
        row = session.resolve_general_evidence(ref, field, require_delivery=delivered)
        if row.fact.get("kind") == "raw_cli":
            raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
        return evidence_pin(row)

    def hypothesis_report(self, ref, subject, directional):
        session = self.session
        report = next((row for row in session.completed_reports.values() if row.report_ref == ref), None)
        return hypothesis_report_pin(
            report, ref, subject, case_id=session.case.case_id, state=session.epistemic,
            scope_revision=session.scope.revision, task_revision=session.case.task.revision,
            material=self.cognition_material,
            delivered=ref in delivered_report_refs(session.trace.events), directional=directional,
        )

    def cognition_graph(self, *, bounded: bool = True) -> dict | None:
        if not self.session.epistemic.has_cognition:
            return None
        return cognition_view(
            self.session.epistemic, self.cognition_material, bounded=bounded,
            resolve_report=self.hypothesis_report,
        )

    def replay_commands(self, devices: Collection[str], *, cli_allowed: bool) -> dict[str, JsonValue] | None:
        adapter = getattr(self.probe_gw, "_adapter", None)
        catalog = getattr(adapter, "command_catalog", None)
        if catalog is None:
            return None
        eligible = sorted(
            device for device in devices
            if cli_allowed and self.session.case.task.can_read(device)
            and device in self.session.inventory.devices and device in catalog
        )
        selected = eligible[:12]
        commands = {device: list(catalog[device][:32]) for device in selected}
        return {
            "commands_by_device": commands,
            "omitted_devices": len(eligible) - len(selected),
            "omitted_commands_by_device": {
                device: len(catalog[device]) - len(commands[device]) for device in selected
                if len(catalog[device]) > len(commands[device])
            },
            "description": "Exact static replay commands; omission does not imply unavailable.",
        }

    def pack(
        self,
        goal: ScopingGoal | None = None,
        *,
        relation_refs: tuple[str, ...] = (),
        evidence_refs: tuple[str, ...] = (),
        skills: SkillSessionState | None = None,
        role_access: EvidenceAccess | None = None,
        take_skill_feedback: bool = False,
        scope: InvestigationScope | None = None,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        scoped_read_operations: dict[str, list[str]] | None = None,
        scoped_devices: frozenset[str] | None = None,
    ) -> ContextPack:
        session = self.session
        pairs = session.current_pairs() if goal is None else ()
        active_ids = session.active_evidence_ids()
        state = self.current_epistemic() if goal is None else EpistemicStateSummary()
        declared_evidence = tuple(
            ref for row in state.hypotheses for ref in row.evidence_refs if ref in active_ids
        )
        finding_evidence = tuple(
            ref for ref in _approved_turn_detail_evidence_ids(state, pairs) if ref in active_ids
        )
        scoping_evidence = (
            (*goal.evidence_refs, *evidence_refs)
            if goal
            else (self.scoping.result.evidence_refs if self.scoping.result else ())
        )
        if goal is None and self.scoping.result is not None:
            relation_refs = self.scoping.result.topology_refs
        if goal is not None:
            relation_refs = (*relation_refs, *goal.relation_refs)
        goal_hints = (
            tuple(
                dict.fromkeys(
                    (
                        *(value for obj in goal.known_objects for value in obj.identity.values()),
                        *goal.boundary_devices,
                    )
                )
            )
            if goal
            else ()
        )
        observations = tuple(
            row for row in session.committed_observations if permitted is None or permitted(row)
        )
        ledger = session.ledger
        if permitted is not None or any(
            row.fact.get("kind") in ROUTE_PROJECTION_KINDS
            for row in session.ledger.active_for_case(session.case.case_id)
        ):
            allowed_observations = {row.observation_id for row in observations}
            access = role_access if goal else session.access
            ledger = InMemoryEvidenceLedger()
            for row in session.ledger.active_for_case(session.case.case_id):
                if (
                    source_observation_ids((row,)) <= allowed_observations
                    and (row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                         or access is not None and access.projection_is_current(row))
                ):
                    ledger.append_once(row)
            pairs = tuple(
                (claim, finding) for claim, finding in pairs
                if finding.evidence_refs and all(ledger.get(ref) is not None for ref in finding.evidence_refs)
            )
        topology_sources = self.topology_sources(permitted, role_access)
        projection = self.structural_projection(
            permitted=permitted, role_access=role_access,
            devices=scoped_devices if scoped_devices is not None else (
                scope.observation_targets if scope is not None else None
            ),
            raw_material=topology_sources,
        )
        state_skills = skills or session.skill_state
        skill_catalog, omitted_skills = state_skills.catalog(
            protocol_domains=session.scope.protocol_domains,
        )
        knowledge_slices, omitted_knowledge_slices = state_skills.slices(
            active_hypotheses=() if goal else session.known_hypotheses,
            applicable_domains=session.scope.protocol_domains if goal else None,
        )
        projection_access = role_access if goal else session.access
        scoped_observations = {
            row.observation_id: row for row in observations
            if (permitted or session.permits_relation_source)(row)
        }

        def context_material_visible(ref: str) -> bool:
            if ref.startswith(("span:", "receipt:")):
                return topology_sources is not None and topology_sources(ref) in scoped_observations
            if ref.startswith(("obs:", "observation:")):
                row = scoped_observations.get(ref.removeprefix("observation:"))
                return (
                    row is not None and row.status is ObservationStatus.SUCCEEDED
                    and all(row.payload.get(key) == value for key, value in session.epochs.model_dump().items())
                )
            row = ledger.get(ref)
            return (
                row is not None and ref in active_ids
                and (row.fact.get("kind") != VRP_TOPOLOGY_FACT
                     or topology_sources is not None and topology_sources(ref) in scoped_observations)
                and source_observation_ids((row,)) <= scoped_observations.keys()
                and row.version.config_epoch == session.epochs.config_epoch
                and row.version.state_epoch == session.epochs.state_epoch
            )

        boundary = scoped_devices if scoped_devices is not None else (
            {name.upper() for name in goal.boundary_devices} if goal else set()
        )
        normalized_goal_hints = {hint.casefold() for hint in goal_hints}
        outside_boundary = session.inventory.devices - boundary
        symptom_indices = {
            index for index, symptom in enumerate(session.case.task.goal.symptoms)
            if any(hint.upper() in boundary or hint.casefold() in normalized_goal_hints
                   for hint in symptom.object_hints)
        } if goal else set()
        handoff_needs = (
            self.scoping.result.unresolved_need_refs
            if goal is None and self.scoping.result is not None else ()
        )
        focus = ContextPackFocus(
            object_hints=goal_hints,
            need_ids=tuple(
                need.need_id for need in session.case_context.needs
                if need.status is not ContextNeedStatus.SUPERSEDED
                and (need.need_id in handoff_needs or symptom_indices.intersection(need.related_symptom_indices))
                and not any(hint.upper() in outside_boundary for hint in need.related_object_hints)
            ),
            evidence_max_items=24 if goal is None else None,
            topology_refs=relation_refs,
            observation_refs=goal.observation_refs
            if goal
            else (self.scoping.result.observation_refs if self.scoping.result else ()),
            evidence_detail_ids=tuple(
                dict.fromkeys(
                    (
                        *(ref for ref in scoping_evidence if ref in active_ids),
                        *declared_evidence,
                        *finding_evidence,
                    )
                )
            ),
        )
        feedback = session.read_feedback
        if permitted is not None and feedback is not None and feedback.observation_id not in allowed_observations:
            feedback = None
        if feedback is not None and projection_access is not None:
            feedback = feedback.model_copy(
                update={
                    "archived_stdout": projection_access.archived_stdout_hint(
                        feedback.observation_id
                    ),
                }
            )
        result = build_context_pack(
            case=session.case,
            scope=scope or session.scope,
            context=session.case_context,
            network_view=session.network_context,
            ledger=ledger,
            capabilities=session.capabilities,
            budget=session.budget,
            budget_stage="VERIFICATION",
            scoped_operations=(
                frozenset(op for operations in (scoped_read_operations or {}).values() for op in operations)
                if goal is not None else None
            ),
            epochs=session.epochs,
            findings=pairs,
            read_feedback=feedback,
            observations=observations,
            relation_projection=projection,
            permitted_context_material=context_material_visible,
            skill_catalog=skill_catalog,
            omitted_skills=omitted_skills,
            knowledge_slices=knowledge_slices,
            omitted_knowledge_slices=omitted_knowledge_slices,
            skill_feedback=(
                state_skills.take_feedback() if goal is None or take_skill_feedback else None
            ),
            retained_spans=projection_access.spans() if projection_access else (),
            hypotheses={
                row.ref: (
                    *row.evidence_refs,
                    *(
                        ref
                        for binding in (*row.supports, *row.conflicts)
                        for ref in binding.basis_ids
                    ),
                )
                for row in state.hypotheses
            },
            focus=focus,
        )
        context_needs = result.context_needs
        if goal is not None:
            outside = session.inventory.devices - boundary
            open_needs, resolved_needs, blocked_needs = [], [], []
            for need in (*context_needs.open, *context_needs.resolved, *context_needs.blocked):
                if goal is not None and any(hint.upper() in outside for hint in need.related_object_hints):
                    continue
                if need.status is ContextNeedStatus.RESOLVED:
                    resolved_needs.append(need)
                elif need.status is not ContextNeedStatus.BLOCKED:
                    open_needs.append(need)
                elif need.block_code is ContextBlockReason.NO_SUPPORTED_CAPABILITY:
                    open_needs.append(need.model_copy(update={
                        "status": ContextNeedStatus.PENDING, "blocked_reason": "", "block_code": None,
                    }))
                else:
                    blocked_needs.append(need)
            context_needs = context_needs.model_copy(update={
                "open": tuple(open_needs), "resolved": tuple(resolved_needs),
                "blocked": tuple(blocked_needs),
            })
        recent_paths = tuple(
            row for row in reversed(self.scoping.history) if row.goal.path_goal is not None
        )[:3]
        path = None
        if goal is None and recent_paths:
            previous = recent_paths[0]
            assert previous.goal.path_goal is not None
            path = reconstruct_path(previous.goal.path_goal, projection, self.current_path_evidence)
            path = path.model_copy(
                update={
                    "case_revision": session.case.revision,
                    "delegation_id": previous.delegation_id,
                }
            )
        focused_devices = (scope or session.scope).observation_targets
        visible_devices = (
            sorted(boundary) if goal else sorted(
                session.inventory.devices, key=lambda name: (name not in focused_devices, name),
            )[:focus.max_items]
        )
        per_device_platform = getattr(self.probe_gw, "_device_platforms", {})
        supported = getattr(getattr(self.probe_gw, "_adapter", None), "supported_operations", None)
        replay = None
        if goal is not None and scoped_read_operations is not None:
            replay = self.replay_commands(
                {device for device, ops in scoped_read_operations.items() if READ_CLI in ops},
                cli_allowed=True,
            )
        elif goal is None and supported is not None:
            supported = frozenset(supported)
            allowed = supported & (session.case.task.allowed_operations - session.case.task.denied_operations)
            replay = self.replay_commands(
                set(visible_devices) & set((scope or session.scope).observation_targets),
                cli_allowed=READ_CLI in allowed,
            )
            summaries = tuple(row for row in result.available_capabilities if row.operation in allowed)
            if READ_CLI in allowed:
                summaries += (CapabilitySummary(operation=READ_CLI,
                                                required_parameters=("command",)),)
            result = result.model_copy(update={
                "available_capabilities": summaries,
                "capability_transparency": result.capability_transparency.model_copy(update={
                    "adapter_can_read_operations": tuple(sorted(supported)),
                    "policy_allowed_operations": tuple(sorted(allowed)),
                }),
            })
        current_refs = projection.citation_basis()
        return result.model_copy(
            update={
                "context_needs": context_needs,
                "question": session.case.task.question,
                "inventory_devices": tuple(visible_devices) if goal is None else (),
                "omitted_inventory_devices": len(session.inventory.devices) - len(visible_devices) if goal is None else 0,
                "device_platforms": {
                    name: per_device_platform[name]
                    for name in visible_devices
                    if session.case.task.can_read(name) and name in per_device_platform
                },
                "device_capabilities": {
                    name: {
                        op: status.value
                        for op, status in ops.items()
                        if op
                        in session.case.task.allowed_operations
                        - session.case.task.denied_operations
                    }
                    for name, ops in session.inventory.device_capabilities.items()
                    if name in visible_devices and session.case.task.can_read(name)
                },
                "finding_summary": tuple(
                    item
                    for item in result.finding_summary
                    if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
                ),
                # L4-P1：持久认识状态随 Pack 投影，Agent 能看到跨轮假设/未知历史，
                # 不需要靠自己的 memory 重建“这条未知之前是否已解决”。
                "epistemic_state": state,
                "question_result": (
                    session.latest_question_result.model_copy(
                        update={"requires_disposition": False}
                    )
                    if session.latest_question_result is not None
                    and session.latest_question_result.link.action_ref
                    in session.acknowledged_question_results
                    else session.latest_question_result
                )
                if goal is None
                else None,
                "authorized_investigation": {
                    **({"static_replay": replay} if replay is not None else {}),
                    "network_view_capabilities": session.network_view_capabilities(permitted),
                    "readable_devices": sorted(
                        session.case.task.readable_devices - session.case.task.denied_read_devices
                    ),
                    "fault_attribution_exclusions": sorted(
                        session.case.task.excluded_fault_targets
                    ),
                    "comparison_only_devices": sorted(
                        (session.case.task.readable_devices - session.case.task.denied_read_devices)
                        & session.case.task.excluded_fault_targets
                    ),
                    "scope_observation_targets": sorted(session.scope.observation_targets),
                    "scope_fault_search_targets": sorted(session.scope.fault_search_targets),
                    "allowed_operations": sorted(
                        session.case.task.allowed_operations - session.case.task.denied_operations
                    ),
                }
                if goal is None else {
                    **({"static_replay": replay} if replay is not None else {}),
                    "network_read_operations_by_device": scoped_read_operations or {},
                    "seeds": sorted({item.upper() for item in goal.boundary_devices} & boundary),
                    "footprint": sorted((scope or session.scope).observation_targets & boundary),
                    "network_view_capabilities": session.network_view_capabilities(permitted),
                },
                "path_result": path,
                "prior_path_goals": tuple(
                    row.goal.path_goal for row in recent_paths if row.goal.path_goal is not None
                ),
                "scoping_result": (
                    self.scoping.result.model_copy(
                        update={
                            "topology_refs": tuple(
                                ref for ref in self.scoping.result.topology_refs
                                if ref in current_refs
                            ),
                            "lead_refs": tuple(
                                lead.id for lead in result.leads
                                if lead.id in self.scoping.result.lead_refs
                            ),
                            "observation_refs": tuple(
                                row.observation_id
                                for row in result.observation_summary
                                if row.observation_id in self.scoping.result.observation_refs
                            ),
                            "scoping_raw_coverage": tuple(
                                coverage for coverage in self.scoping.result.scoping_raw_coverage
                                if any(
                                    row.observation_id == coverage.observation_id
                                    and row.epochs == result.target_epochs
                                    for row in result.observation_summary
                                )
                                and projection_access is not None
                                and projection_access.archived_stdout_hint(
                                    coverage.observation_id, include_incomplete=True,
                                ) is not None
                            ),
                            "evidence_refs": tuple(
                                row.evidence_id
                                for row in result.evidence_summary
                                if row.evidence_id in self.scoping.result.evidence_refs
                                and row.active
                                and row.epoch_match is EpochMatch.MATCH
                            ),
                            "path_result": None,
                            "span_refs": tuple(
                                ref
                                for ref in self.scoping.result.span_refs
                                if any(row.span_id == ref for row in result.retained_spans)
                            ),
                        }
                    )
                    if goal is None and self.scoping.result
                    else None
                ),
                "evidence_access_options": (
                    {
                        "available": True,
                        "raw_text_authorized": session.allow_model_raw_output,
                        "remaining": projection_access.remaining(),
                        "query_topology": True,
                        "get_reasoning_graph": goal is None,
                    }
                    if projection_access
                    else {}
                ),
            }
        )

    @staticmethod
    def scoping_model_input(context: ContextPack) -> dict:
        """Project only the materials and authorization needed by Scoping."""
        view = context.model_dump(
            mode="json", exclude_defaults=True,
            include={
                "diagnosis_goal": {"symptoms": True},
                "device_platforms": True, "device_capabilities": True,
                "task_constraints": {
                    "excluded_fault_targets", "denied_read_devices",
                    "denied_operations", "allowed_config_sections", "denied_config_sections",
                },
                "authorized_investigation": True,
                "topology": True, "context_needs": {"open", "resolved", "blocked"},
                "leads": True, "evidence_summary": True, "observation_summary": True,
                "available_capabilities": True, "retained_spans": True,
                "skill_catalog": True, "knowledge_slices": True, "skill_feedback": True,
            },
        )
        if (feedback := view.get("skill_feedback")) and feedback.get("status") in {"REUSED", "LOADED"}:
            feedback["message"] = feedback["message"].partition("\n")[0]
        if limits := scoping_task_limits(context.question):
            view["user_constraints"] = list(limits)
        for operation in view.get("available_capabilities", []):
            if "parameters" in operation:
                operation["parameters"] = compact_schema(operation["parameters"], description_limit=120)
        for row in view.get("observation_summary", []):
            row.pop("epochs", None)
        for row in view.get("evidence_summary", []):
            row.pop("version", None)
        for bucket in view.get("context_needs", {}).values():
            for row in bucket:
                row.pop("revision", None)
        return view

    def decision_input(
        self,
        context: ContextPack,
        *,
        category: DiagnosisDecision = DiagnosisDecision.CONTINUE,
        state: EpistemicStateSummary | None = None,
        turn: DiagnosisTurn | None = None,
        claim_material: Mapping[str, tuple[str, ...]] | None = None,
    ) -> DiagnosisDecisionInput:
        session = self.session
        state = state if state is not None else context.epistemic_state
        proposal = turn.decision_proposal if turn else None
        handled = (
            {
                ref
                for row in proposal.contradictions
                for ref in (*row.evidence_refs, *row.finding_refs)
            }
            if proposal
            else set()
        )
        active_evidence = set(session.current_general_evidence(strict_epochs=True))
        if claim_material:
            active_evidence.update(self.current_claim_evidence(claim_material, strict_epochs=True))
        if handled and claim_material:
            for ref, material in claim_material.items():
                sources = active_evidence.intersection(material)
                if sources and sources <= handled:
                    handled.add(ref)
        return build_decision_input(
            case_id=session.case.case_id,
            case_revision=session.case.revision,
            scope_revision=context.investigation_scope.revision,
            decision_category=category.value,
            evidence_version=evidence_version(
                session.epochs, session.ledger.active_for_case(session.case.case_id)
            ),
            hypotheses=[row.model_dump(mode="json") for row in state.hypotheses],
            critical_unknowns=[row.model_dump(mode="json") for row in state.critical_unknowns],
            available_evidence=frozenset(active_evidence),
            budget_used={key.value: value for key, value in session.budget.used.items()},
            budget_limits={key.value: value for key, value in session.budget.limits.items()},
            constraints=tuple(sorted(session.case.task.excluded_fault_targets)),
            selected_refs=frozenset(proposal.selected_hypotheses if proposal else ()),
            grounded_anchor_refs=frozenset(row.hypothesis_ref for row in proposal.anchors)
            if proposal
            else frozenset(),
            handled_conflicts=frozenset(handled),
        )

    def model_input(self, context: ContextPack) -> JsonValue:
        session = self.session
        self.model_context = context
        self.general_scoping = context.scoping_result
        self.general_question_result = context.question_result
        self.general_questions = [
            {"question_id": row.question_id, "ref": row.ref, "disposition": row.disposition}
            for row in context.epistemic_state.critical_unknowns
        ]
        self.general_knowledge = tuple(
            session.skill_state.canonical_ref(item) for item in context.knowledge_slices
        )
        if context.path_result is not None:
            path = context.path_result
            session.trace.append(
                "diagnosis_path_context",
                {
                    "delegation_id": path.delegation_id,
                    "case_revision": session.case.revision,
                    "completeness": path.completeness,
                    "relation_refs": list(
                        dict.fromkeys(
                            ref
                            for chain in path.paths
                            for hop in chain.hops
                            for ref in hop.edge_refs
                        )
                    ),
                    "gaps": [gap.reason for gap in path.gaps],
                },
            )
        if context.read_feedback is not None:
            session.trace.append(
                "diagnosis_read_context",
                {
                    "case_revision": session.case.revision,
                    "observation_id": context.read_feedback.observation_id,
                    "visible_evidence_refs": [
                        row.evidence_id
                        for row in context.evidence_summary
                        if row.observation_id == context.read_feedback.observation_id
                    ],
                },
            )
        decision = self.decision_input(context).model_dump(mode="json")
        self.model_snapshot = (
            session.case.revision,
            context.investigation_scope.revision,
            str(decision["evidence_version"]),
        )
        for field in ("case_revision", "scope_revision", "evidence_version"):
            decision.pop(field, None)
        records, _ = self.assessment_records(session.completed_assessments.values())
        decision["current_hva_assessment_ids"] = sorted(records)
        decision["verification_goal_critiques"] = [
            {"goal_id": checkpoint.assignment.goal.goal_id, "ref": row.ref,
             "kind": row.goal_critique, "statement": row.statement}
            for checkpoint in session.epistemic_commits[-8:]
            if checkpoint.termination == "REPORTED" and checkpoint.epochs == session.epochs
            and checkpoint.task == session.case.task
            and checkpoint.context.scope_revision == session.scope.revision
            and (report := session.completed_reports.get(checkpoint.assignment.goal.goal_id))
            and report.agent_reported and not report.interaction_error
            for row in checkpoint.cognition
            if row.ref in report.cognition_refs
            and row.goal_critique is not None and not row.withdrawn
        ][-8:]
        material = self.shared_claim_material(context) if records else {}
        decision["directional_hva_assessment_ids"] = sorted(material)
        decision["conclusion_readiness"] = {}
        delivered = delivered_report_refs(session.trace.events)
        if context.epistemic_state.hypotheses:
            for hypothesis in context.epistemic_state.hypotheses:
                current = applicable_reports(
                    session, hypothesis.ref, self.cognition_material, delivered=False,
                )
                refs, refutations = proven_support(current)
                refs &= delivered
                decision["conclusion_readiness"][hypothesis.ref] = {
                    "eligible_hva_report_refs": sorted(refs),
                    "full_mechanism_refutation_refs": sorted(refutations),
                    "e_gate": (
                        "SATISFIED" if refs else "CONTESTED" if refutations
                        else "REQUIRES_INDEPENDENT_HVA_REPORT"
                    ),
                    "unresolved_necessary_conditions": sorted(
                        set(hypothesis.necessary_unknown_refs) - {
                            row.ref for row in context.epistemic_state.critical_unknowns
                            if row.disposition == "ANSWERED"
                        }
                    ),
                }
        decision["verification_reports"] = [
            report_wire(report) for report in session.completed_reports.values()
            if report.report_ref in delivered
        ][-12:]
        questions = context.epistemic_state.critical_unknowns
        latest = context.question_result
        decision["investigation_focus"] = {
            "pending_question_results": [
                {
                    "question_ref": ref,
                    "result_ref": pending.link.action_ref,
                    "status": pending.status,
                    "outcome": pending.outcome,
                    "evidence_refs": list(pending.evidence_refs),
                    "finding_refs": list(pending.finding_refs),
                    "assessment_refs": list(pending.assessment_refs),
                }
                for ref, pending in session.pending_question_results.items()
            ],
            "last_targeted_question": next(
                (
                    row.question
                    for row in questions
                    if latest is not None and row.question_id == latest.link.question_id
                ),
                None,
            ),
            "established_answers": [
                {
                    "question_ref": row.ref,
                    "question": row.question,
                    "answer": row.answer,
                    "basis_refs": list(row.answer_basis_refs),
                }
                for row in sorted(questions, key=lambda item: item.last_revision, reverse=True)
                if row.disposition == "ANSWERED"
            ][:4],
            "open_question_refs": [row.ref for row in questions if row.disposition == "OPEN"][:8],
            "applicable_direct_report_answers": [
                {
                    "basis_ref": row.assessment_id,
                    "question_ref": latest.link.question_ref,
                    "explanation": row.proposal.explanation,
                    "limitations": list(row.proposal.limitations),
                }
                for row in session.question_report.accepted_assessments
                if row.direct_goal_answer
                and row.assessment_id in latest.assessment_refs
                and row.assessment_id
                in session.question_report.agent_assessment.basis_assessment_refs
            ]
            if (
                latest is not None
                and session.question_report is not None
                and session.question_report.agent_assessment is not None
                and session.question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            )
            else [],
        }
        current_stalls = [
            record
            for (scope_key, _), record in self.progress.stalled_actions.items()
            if scope_key == self.progress.stall_scope()
        ]
        if current_stalls:
            decision["stalled_investigations"] = {
                "actions": list[JsonValue](current_stalls[-8:]),
                "devices": list(self.progress.stalled_devices),
                "alternative_targets": list[JsonValue](self.progress.stall_alternatives()),
                "next_step": self.progress.stall_guidance(),
            }
        decision["action_availability"] = self.action_availability(context)
        decision["investigation_progress"] = self.investigation_progress(context)
        return decision

    def investigation_progress(self, context: ContextPack) -> dict[str, JsonValue]:
        return {
            "consecutive_no_progress": self.progress.no_progress,
            "last_round": self.progress.last_round,
            "replanning_used": self.progress.replanning_used,
            "awaiting_evidence_confirmation": self.progress.pending_evidence_progress,
            **({
                "conditional_paths": self.replanning_paths(context),
                "guidance": (
                    "The last completed round added none of the tracked changes. "
                    "An OK archive reply may only reproduce confirmed material."
                    if self.progress.no_progress == 1 else
                    "Repeated rounds have added no observations, coverage, committed knowledge "
                    "or verification feedback. Use a different applicable path or abstain."
                ),
            } if self.progress.no_progress else {}),
        }

    def action_availability(self, context: ContextPack) -> dict[str, JsonValue]:
        session = self.session
        state = context.epistemic_state
        allowed_reads = (
            session.case.task.allowed_operations
            & (session.capabilities.operations | {READ_CLI}) - session.case.task.denied_operations
        )
        adapter = getattr(self.probe_gw, "_adapter", None)
        if (supported := getattr(adapter, "supported_operations", None)) is not None:
            allowed_reads &= supported
        verification_devices = sorted(
            set(context.investigation_scope.observation_targets)
            & session.case.task.readable_devices - session.case.task.denied_read_devices
        )
        read_unavailable = (
            "GDA_READS_AWAIT_FIRST_HANDOFF"
            if session.gda_read_gate_blocked(state.hypotheses)
            else "RAW_OUTPUT_ARCHIVE_FAILED"
            if session.archive_failed
            else "NETWORK_READ_BUDGET_EXHAUSTED"
            if session.budget.available(BudgetResource.NETWORK_READ) == 0
            else "NO_AUTHORIZED_READ_OPERATION"
            if not allowed_reads or not verification_devices
            else None
        )
        availability: dict[str, JsonValue] = {
            "VERIFY_OPEN": {
                "available": bool(
                    verification_devices
                    and not session.archive_failed
                    and session.budget.available(BudgetResource.LLM_CALL) > 2
                ),
                "target_devices": list[JsonValue](verification_devices),
            },
            "verification_request_guidance": (
                "Use authorized material or an executable collection path. "
                "A local goal may omit question_ref."
            ),
            "authorized_network_operations": list[JsonValue](sorted(allowed_reads))
            if read_unavailable is None else [],
            "network_read_unavailable_reason": read_unavailable,
            "remaining_network_reads": session.budget.available(BudgetResource.NETWORK_READ),
            "remaining_formal_verification_steps": session.budget.available(
                BudgetResource.VERIFY_STEP
            ),
        }
        if read_unavailable == "GDA_READS_AWAIT_FIRST_HANDOFF":
            availability["read_gate_guidance"] = {
                "hypothesis_refs": [
                    row.ref for row in state.hypotheses
                    if row.assessment not in {"REFUTED", "RETIRED"}
                    and row.investigation_priority != "STOPPED"
                ],
                "open_question_refs": [
                    row.ref for row in state.critical_unknowns if row.disposition == "OPEN"
                ][:8],
                "next_step": (
                    "GDA physical reads, including delegated Scoping reads, await a valid HVA "
                    "handoff. Propose verify_open with a concrete target and authorized material "
                    "or collection needs. A local goal may omit question_ref. Pool queries, "
                    "reasoning revisions and abstain remain available."
                ),
            }
        return availability

    def replanning_paths(self, context: ContextPack) -> list[str]:
        """Find concrete starting points for another decision using current authority."""
        session = self.session
        if self.progress.hard_stop() or session.read_seconds() <= 0:
            return []
        paths = []
        material = any(
            row.active and row.epoch_match is EpochMatch.MATCH
            and row.fact.get("kind") not in {"raw_cli", *ROUTE_PROJECTION_KINDS}
            for row in context.evidence_summary
        ) or any(
            row.epoch_match is EpochMatch.MATCH and not row.unavailable_evidence_refs
            for row in context.finding_summary
        )
        finding_refs = frozenset(row.finding.finding_id for row in context.finding_summary)
        delivered = any(self.question_basis_is_current(ref, finding_refs)
                        for ref in session.delivered_question_basis)
        access = session.access
        if material or delivered or (access is not None and access.delivered_windows()):
            paths.append("Revise reasoning using applicable delivered evidence or assessments.")
        archive = False
        if access is not None and access.available(BudgetResource.EVIDENCE_ACCESS) > 0:
            for row in context.observation_summary:
                coverage = access.stdout_coverage(row.observation_id)
                if (
                    coverage is None or not access.raw_turn_capacity()
                    or 2 * coverage["captured_bytes"]
                    > access.available(BudgetResource.ARCHIVE_SCAN_BYTES)
                ):
                    continue
                archive = True
                if coverage["unread_ranges"]:
                    paths.append("Inspect a relevant uncovered range of an authorized archive.")
                    break
        collection = self._recovery_can_collect(context)
        if collection and not session.gda_read_gate_blocked(context.epistemic_state.hypotheses):
            paths.append("Collect a different authorized observation.")
        if (
            (material or archive or collection)
            and session.budget.available(BudgetResource.LLM_CALL) > 2
            and set(context.investigation_scope.observation_targets)
            & session.case.task.readable_devices - session.case.task.denied_read_devices
        ):
            paths.append("Propose a scoped verify_open goal if an authorized HVA path applies.")
        return paths

    def _recovery_can_collect(self, context: ContextPack) -> bool:
        session = self.session
        task = session.case.task
        if session.budget.available(BudgetResource.NETWORK_READ) == 0:
            return False
        devices = (session.scope.observation_targets & task.readable_devices
                   & session.inventory.devices) - task.denied_read_devices
        if alternatives := self.progress.stall_alternatives():
            devices &= set(alternatives)
        allowed = task.allowed_operations - task.denied_operations
        adapter = getattr(self.probe_gw, "_adapter", None)
        if (supported := getattr(adapter, "supported_operations", None)) is not None:
            allowed &= supported
        structured = (allowed & session.capabilities.operations) - {READ_CLI}
        if any(
            context.device_capabilities.get(device, {}).get(operation) != "UNSUPPORTED"
            for device in devices for operation in structured
        ):
            return True
        if READ_CLI not in allowed:
            return False
        replay = "static_replay" in context.authorized_investigation
        observed = {
            (row.device, row.request.args.get("command"))
            for row in session.committed_observations
            if row.request is not None and row.operation == READ_CLI
        } if replay else set()
        for device in sorted(devices):
            for command in self.probe_gw.cli_command_examples(device):
                if (device, command) in observed:
                    continue
                try:
                    self.probe_gw.admit_cli_request(ReadRequest(
                        request_id="recovery-path-check", case_id=session.case.case_id,
                        device=device, operation=READ_CLI, args={"command": command},
                    ))
                except (PermissionDenied, ContractViolation, UnsupportedCapability):
                    continue
                return True
        return False
