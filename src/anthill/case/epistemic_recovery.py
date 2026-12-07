"""Read-only applicability and projection of a committed diagnosis."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import perf_counter
from typing import Any, cast

from pydantic import JsonValue, ValidationError

from anthill.case.epistemic_history import (
    EPISTEMIC_SCHEMA_VERSION,
    EpistemicCommit,
    KnowledgeProjection,
)
from anthill.case.orchestration.assessment_projection import project_assessment
from anthill.case.orchestration.cognition import cognition_view, evidence_pin, topology_ref, topology_version
from anthill.case.orchestration.decision_admission import (
    evidence_version,
    mechanism_binding_current,
)
from anthill.case.orchestration.epistemic_state import (
    topology_citation_pins,
    EpistemicState,
    interpretation_json,
    project_hypothesis_basis,
)
from anthill.case.orchestration.explanation_graph import build_explanation_graph
from anthill.case.orchestration.report_admission import (
    hypothesis_report_pin, matches_assignment, native_report_action, report_assignment_started,
    report_is_current, report_wire,
)
from anthill.case.orchestration.verification_admission import read_option_key
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.cognition import CognitionCommit
from anthill.contracts.context_pack import ContextEpochs, QuestionInvestigationResult
from anthill.contracts.enums import TruthValue
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import AssessmentRecord, ObligationStatus, VerificationReport
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.coverage import observed_absence_domain
from anthill.evidence.interpreter import RAW_CLI_PARSER_VERSION
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.topology_query import select_topology
from anthill.network.raw_outputs import RawOutputError
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT, vrp_evidence_fact, vrp_facts


def _observed_material(source: ObservationRecord) -> tuple[object, ...]:
    """Identify a comparable sample without counting a reissued request as progress."""
    return (
        read_option_key(source.request) if source.request else None,
        source.payload.get("config_epoch"), source.payload.get("state_epoch"),
        source.status, source.truncated,
        tuple((ref.stream, ref.digest) for ref in source.raw_output_refs),
    )


def recover_epistemic_projection(
    tx: DomainTransaction,
    store: SQLiteDomainStore,
    case: CaseRecord,
    events: tuple[dict[str, JsonValue], ...],
    *,
    epochs: ContextEpochs | None,
    host_policy: HostPolicy | None,
    allow_raw: bool,
    freshness_seconds: int,
    make_host: Callable[[DomainTransaction, CaseRecord, InMemoryEvidenceLedger], VerificationHost],
) -> dict[str, Any]:
    started = perf_counter()
    now = datetime.now(UTC)
    case_id = case.case_id
    epochs_known = bool(epochs and epochs.config_epoch and epochs.state_epoch)
    scope = tx.scope(case_id)
    state = EpistemicState(case_id=case_id)
    assessments: dict[str, AssessmentRecord] = {}
    history: dict[str, tuple[EpistemicCommit, VerificationReport | None]] = {}
    knowledge: dict[tuple[str, str], KnowledgeProjection] = {}
    general_delivered: set[str] = set()
    delivered_reports: set[str] = set()
    independent_reports: dict[str, VerificationReport] = {}
    general_receipts: dict[str, dict[str, JsonValue]] = {}
    limitations: list[str] = []
    history_valid = True
    started_assignments: set[str] = set()

    for index, event in enumerate(events, 1):
        kind, payload = event.get("kind"), event.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "verification_started" and isinstance(ref := payload.get("assignment_ref"), str):
            started_assignments.add(ref)
        if kind == "verification_report_delivered":
            delivered = independent_reports.get(payload.get("report_ref"))
            if delivered and {key: value for key, value in payload.items() if key != "invocation"} == report_wire(delivered):
                delivered_reports.add(delivered.report_ref)
        if kind == "cognition_committed":
            try:
                cognition = CognitionCommit.model_validate(payload)
                if (
                    cognition.producer.assignment_ref
                    and cognition.producer.assignment_ref not in started_assignments
                ):
                    raise ContractViolation("COGNITION_ASSIGNMENT_NOT_STARTED")
                state.record_cognition(cognition)
            except (ValidationError, ContractViolation) as exc:
                raise ContractViolation("COGNITION_HISTORY_INVALID") from exc
            continue
        raw_commit = event.get("epistemic_commit")
        if isinstance(raw_commit, dict) and raw_commit.get("schema_version") != EPISTEMIC_SCHEMA_VERSION:
            raise ContractViolation(
                "EPISTEMIC_SCHEMA_UNSUPPORTED: start a new Case or rerun the experiment"
            )
        if kind == "verification_report" and raw_commit is None and not (
            payload.get("reused_goal_ref")
            or (str(payload.get("assignment_ref", "")).startswith("unissued:")
                and payload.get("rounds") == 0 and payload.get("status") == "BLOCKED")
        ):
            raise ContractViolation(
                "EPISTEMIC_SCHEMA_UNSUPPORTED: start a new Case or rerun the experiment"
            )
        try:
            if kind == "diagnosis_turn":
                revision = payload.get("diagnosis_revision")
                if type(revision) is int:
                    state.record_turn(
                        payload, revision=revision,
                    )
                else:
                    history_valid = False
                    limitations.append(f"TURN_REVISION_UNAVAILABLE:{index}")
            if kind == "diagnosis_question_disposition":
                state.record_question_dispositions(
                    cast(list[dict[str, Any]], payload["question_dispositions"]),
                    cast(int, payload["diagnosis_revision"]),
                )
            if kind == "evidence_window_delivered" and (
                payload.get("substantive") is True
                and str(payload.get("actor", "")).startswith("diagnosis.general:")
                and isinstance(receipt_id := payload.get("receipt_id"), str)
            ):
                general_receipts[f"receipt:{receipt_id}"] = payload
            if kind in {
                "diagnosis_read", "diagnosis_turn_rejected", "evidence_access",
                "diagnosis_verification_feedback", "diagnosis_scoping_feedback",
            } and (
                result := payload.get("question_result")
            ) is not None and kind != "diagnosis_turn_rejected":
                state.record_question_result(QuestionInvestigationResult.model_validate(result))
            if kind == "skill_loaded" and payload.get("knowledge_projection"):
                item = KnowledgeProjection.model_validate(payload["knowledge_projection"])
                if not isinstance(actor := payload.get("actor"), str) or not item.integrity_ok():
                    raise ContractViolation(f"KNOWLEDGE_HISTORY_INVALID:{item.ref}")
                prior = knowledge.setdefault((actor, item.ref), item)
                if (prior.projection_digest, prior.slice.content_digest) != (
                    item.projection_digest, item.slice.content_digest,
                ):
                    raise ContractViolation(f"KNOWLEDGE_HISTORY_CONFLICT:{item.ref}")
            if kind == "diagnosis_knowledge_delivered":
                delivered_refs = payload.get("knowledge_refs")
                if isinstance(delivered_refs, list):
                    general_delivered.update(ref for ref in delivered_refs if isinstance(ref, str))
            if raw_commit is None:
                continue
            if not isinstance(raw_commit, dict):
                raise ContractViolation("EPISTEMIC_INVALID_COMMIT")
            report = (
                VerificationReport.from_journal(payload) if kind == "verification_report"
                else None
            )
            # Old checkpoints serialized an empty Goal field that had no admitted values.
            assignment_data = raw_commit.get("assignment")
            if isinstance(assignment_data, dict) and isinstance(goal_data := assignment_data.get("goal"), dict):
                if goal_data.get("causal_link_refs") == []:
                    assignment_data = {
                        **assignment_data,
                        "goal": {key: value for key, value in goal_data.items() if key != "causal_link_refs"},
                    }
                    raw_commit = {**raw_commit, "assignment": assignment_data}
            checkpoint = EpistemicCommit.model_validate(
                {**raw_commit, "records": report.accepted_assessments}
                if report is not None and not report.report_ref else raw_commit
            )
            assignment = checkpoint.assignment
            if assignment.goal.case_id != case_id:
                raise ContractViolation("EPISTEMIC_CROSS_CASE_REFERENCE")
            if report is not None and not report.report_ref and (
                (report.case_id, report.goal_id, report.assignment_ref, report.accepted_assessments)
                != (case_id, assignment.goal.goal_id, assignment.assignment_ref, checkpoint.records)
                or report.goal_question not in {None, assignment.goal.question}
                or report.goal_analysis != checkpoint.goal_analysis
                or report.goal_analysis_history != checkpoint.goal_analysis_history
            ):
                raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
            if report is not None and report.report_ref:
                if (
                    not matches_assignment(report, assignment)
                    or report.scope_revision != assignment.granted_scope.revision
                    or report.task_revision != checkpoint.task.revision
                    or not report_assignment_started(events[:index - 1], assignment)
                    or not any(native_report_action(event, report) for event in events[:index - 1])
                    or report.report_ref in independent_reports
                ):
                    raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
            analyses = checkpoint.goal_analysis_history
            if analyses and (
                analyses[-1] != checkpoint.goal_analysis
                or any(before == after for before, after in zip(analyses, analyses[1:]))
            ):
                raise ContractViolation("EPISTEMIC_GOAL_ANALYSIS_HISTORY_MISMATCH")
            current_analyses = analyses or (
                (checkpoint.goal_analysis,) if checkpoint.goal_analysis is not None else ()
            )
            prior_commit = history.get(assignment.assignment_ref)
            if prior_commit is not None and prior_commit != (checkpoint, report):
                previous, _ = prior_commit
                previous_analyses = previous.goal_analysis_history or (
                    (previous.goal_analysis,) if previous.goal_analysis is not None else ()
                )
                if (
                    previous.termination != "CHECKPOINT" or previous.assignment != assignment
                    or previous.task != checkpoint.task
                    or previous_analyses != current_analyses[:len(previous_analyses)]
                    or not set(row.assessment_id for row in previous.records)
                    <= {row.assessment_id for row in checkpoint.records}
                ):
                    raise ContractViolation(
                        f"EPISTEMIC_ASSIGNMENT_COLLISION:{assignment.assignment_ref}"
                    )
            history[assignment.assignment_ref] = (checkpoint, report)
            if report is not None and report.report_ref:
                independent_reports[report.report_ref] = report
            for row in checkpoint.records:
                if (row.case_id, row.goal_id, row.assignment_ref, row.producer_ref) != (
                    case_id, assignment.goal.goal_id, assignment.assignment_ref,
                    assignment.assignment_ref,
                ) or assessments.setdefault(row.assessment_id, row) != row:
                    raise ContractViolation(f"EPISTEMIC_ASSESSMENT_COLLISION:{row.assessment_id}")
        except (ValidationError, ContractViolation, KeyError, TypeError, ValueError) as exc:
            history_valid = False
            limitations.append(f"EPISTEMIC_HISTORY_INVALID:{index}:{type(exc).__name__}")

    historical = tx.evidence(case_id, include_invalid=True)
    active = {row.evidence_id for row in tx.evidence(case_id)}
    observations = {row.observation_id: row for row in tx.observations(case_id)}
    findings = {row.finding_id: row for row in tx.findings(case_id)}
    archive = store.raw_outputs(case_id)
    ledger = InMemoryEvidenceLedger()
    for row in historical:
        ledger.append_once(row)
    for invalidation in tx.case_invalidations(case_id):
        ledger.record_invalidation(invalidation)
    host = make_host(tx, case, ledger)
    authority_seconds = perf_counter() - started
    material_started = perf_counter()
    archive_issues: dict[str, str | None] = {}

    def observation_issue(ref: str, horizon: int) -> str | None:
        source = observations.get(ref)
        if source is None or source.case_id != case_id:
            return "OBSERVATION_NOT_COMMITTED"
        if source.request is None or not source.matches_request(source.request):
            return "OBSERVATION_REQUEST_UNAVAILABLE"
        if host_policy is not None and (
            source.device not in host_policy.readable_devices
            or source.request.operation not in host_policy.allowed_operations
        ):
            return "OBSERVATION_PERMISSION_REVOKED"
        try:
            host.permissions.check(case.task, source.request)
        except (ContractViolation, PermissionDenied, UnsupportedCapability):
            return "OBSERVATION_PERMISSION_REVOKED"
        if epochs is None or not epochs_known:
            return "CURRENT_EPOCH_UNCONFIRMED"
        if any(source.payload.get(key) != value for key, value in epochs.model_dump().items()):
            return "OBSERVATION_EPOCH_NOT_CURRENT"
        if not now - timedelta(seconds=horizon) <= source.collected_at <= now:
            return "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW"
        if ref not in archive_issues:
            issue = None
            if source.raw_archive_status != "AVAILABLE" or not source.raw_output_refs:
                issue = "OBSERVATION_ARCHIVE_UNAVAILABLE"
            else:
                try:
                    for blob in source.raw_output_refs:
                        archive.read_range(blob.digest, blob.captured_bytes, 0, 0)
                except RawOutputError as exc:
                    issue = str(exc)
            archive_issues[ref] = issue
        return archive_issues[ref]

    evidence = {row.evidence_id: row for row in historical}

    def evidence_issue(ref: str, horizon: int, *, open_assessment: bool = False) -> str | None:
        row = evidence.get(ref)
        if row is None or ref not in active:
            return "EVIDENCE_NOT_CURRENT"
        source = observations.get(row.observation_id)
        if row.fact.get("kind") == VRP_TOPOLOGY_FACT and open_assessment:
            if source is None or vrp_evidence_fact(row, source, vrp_facts(source)) is None:
                return "VRP_SOURCE_MISMATCH"
        raw_evidence = (
            open_assessment and row.parser_version == RAW_CLI_PARSER_VERSION
            and row.fact.get("kind") == "raw_cli"
        )
        if (
            row.parser_version not in host.runtime.parser_versions and not raw_evidence
            and not (open_assessment and row.fact.get("kind") == VRP_TOPOLOGY_FACT)
        ):
            return "EVIDENCE_PARSER_VERSION_NOT_CURRENT"
        return observation_issue(row.observation_id, horizon) or (
            "EVIDENCE_VERSION_NOT_CURRENT" if source is None or epochs is None
            or row.version.observed_at != source.collected_at
            or (row.version.config_epoch, row.version.state_epoch)
            != (epochs.config_epoch, epochs.state_epoch) else None
        )

    current_findings: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
    for checkpoint, report in history.values():
        assignment = checkpoint.assignment
        if (
            not history_valid or epochs is None or checkpoint.task != case.task
            or assignment.granted_scope.revision != scope.revision
        ):
            continue
        horizon = min(freshness_seconds, checkpoint.freshness_seconds)
        rows = report.obligations if report is not None else checkpoint.obligations
        obligations = {
            row.claim_id: row for row in rows
            if row.assignment_ref == assignment.assignment_ref
            and row.goal_id == assignment.goal.goal_id
        }
        refs = report.current_finding_refs if report is not None else tuple(
            row.finding_ref for row in obligations.values()
            if row.status == ObligationStatus.DISCHARGED and row.finding_ref is not None
        )
        candidates = {}
        for ref in refs:
            claim, finding = checkpoint.finding_claims.get(ref), findings.get(ref)
            if claim is None or finding is None or not finding.evidence_refs or any(
                evidence_issue(item, horizon) for item in finding.evidence_refs
            ):
                continue
            if report is None and (
                (obligation := obligations.get(finding.claim_id)) is None
                or obligation.finding_ref != ref or obligation.evaluation != finding.evaluation
                or finding.assertion_truth not in {TruthValue.TRUE, TruthValue.FALSE}
            ):
                continue
            try:
                if host.current_findings(assignment, ((claim, finding),)):
                    candidates[finding.claim_id] = (claim, finding)
            except (ContractViolation, PermissionDenied, UnsupportedCapability, ValueError):
                continue
        claim_by_obligation = {row.obligation_id: row.claim_id for row in obligations.values()}
        while True:
            unresolved = {
                claim_id for claim_id in candidates
                if claim_id in obligations and any(
                    (dependency := claim_by_obligation.get(ref)) not in candidates
                    or candidates[dependency][1].assertion_truth != TruthValue.TRUE
                    for ref in obligations[claim_id].requires_true
                )
            }
            if not unresolved:
                break
            for ref in unresolved:
                del candidates[ref]
        current_findings.update((finding.finding_id, (claim, finding))
                                for claim, finding in candidates.values())

    hypotheses = {row.ref: row for row in state.summary().hypotheses}
    projections = {}
    all_spans = {span.span_id: span for span in tx.spans(case_id, limit=-1)}
    current_spans: set[str] = set()
    projected: list[dict[str, Any]] = []
    aggregate_seconds = 0.0
    try:
        _, budget = tx.budget(case_id, "VERIFICATION")
        available = {key.value: budget.available(key) for key in budget.limits}
    except KeyError:
        available = {}
    for checkpoint, report in history.values():
        historical_result = report.agent_assessment if report is not None else None
        if historical_result is None and not checkpoint.records:
            continue
        assignment = checkpoint.assignment
        context = checkpoint.context
        horizon = min(freshness_seconds, checkpoint.freshness_seconds)
        assignment_current = (
            history_valid and context.assignment_applicable and checkpoint.task == case.task
            and assignment.granted_scope.revision == scope.revision
        )
        hypothesis_binding_current = (
            set(checkpoint.hypothesis_revisions) == set(assignment.goal.hypothesis_refs)
            and all(
                (hypothesis := hypotheses.get(ref)) is not None and (
                    mechanism_binding_current(hypothesis, revision)
                    if assignment.goal.mechanism_subject == ref
                    else hypothesis.last_revision == revision
                )
                for ref, revision in checkpoint.hypothesis_revisions.items()
            )
        )
        issues = dict(context.material_issues)
        spans = {}
        for ref, origin in context.spans.items():
            span = all_spans.get(ref)
            source_issue = observation_issue(origin, horizon)
            if not allow_raw:
                issues[ref] = "RAW_ACCESS_REVOKED"
            elif source_issue:
                issues[ref] = source_issue
            elif span is None or span.observation_id != origin:
                issues[ref] = "SPAN_HISTORY_UNAVAILABLE"
            else:
                try:
                    blob = next((
                        item for item in observations[origin].raw_output_refs
                        if item.stream == span.stream and item.digest == span.blob_digest
                    ), None)
                    if blob is None:
                        raise RawOutputError("SPAN_ARCHIVE_REFERENCE_MISMATCH")
                    window = archive.read_range(
                        blob.digest, blob.captured_bytes, span.start_byte, span.end_byte,
                    )
                    if sha256(window.data).hexdigest() != span.slice_digest:
                        raise RawOutputError("SPAN_DIGEST_MISMATCH")
                    spans[ref] = origin
                except RawOutputError as exc:
                    issues[ref] = str(exc)

        scoped_evidence = {}
        for ref, origin in context.evidence.items():
            issue = evidence_issue(ref, horizon, open_assessment=True)
            if issue is None and evidence[ref].observation_id == origin:
                scoped_evidence[ref] = origin
            else:
                issues[ref] = issue or "EVIDENCE_OBSERVATION_CHANGED"

        interpretations = {
            ref: refs for ref, refs in context.interpretations.items()
            if set(refs) <= spans.keys() and ref in checkpoint.interpretation_revisions
            and state.interpretation_is_current(ref, checkpoint.interpretation_revisions[ref])
        }
        delivered = {ref for delivery in checkpoint.knowledge_deliveries for ref in delivery}
        verified_knowledge = {
            ref for ref in delivered if (assignment.assignment_ref, ref) in knowledge
        }
        for ref in tuple(interpretations):
            revision = checkpoint.interpretation_revisions[ref]
            pending = [(ref, revision)]
            seen = set()
            while pending:
                identity = pending.pop()
                if identity in seen:
                    continue
                seen.add(identity)
                row = state.interpretation_history[identity]
                if any(("diagnosis.general", k) not in knowledge or k not in general_delivered
                       for k in row.knowledge_refs):
                    del interpretations[ref]
                    break
                pending.extend(row.dependency_revisions)

        scoped_findings = (
            host.scoped_findings(assignment, current_findings.values()) if assignment_current else ()
        )
        for _, finding in scoped_findings:
            for ref in finding.evidence_refs:
                if evidence_issue(ref, horizon) is None:
                    scoped_evidence[ref] = evidence[ref].observation_id
        origins = set(spans.values()) | set(scoped_evidence.values())
        basis_issues = {
            row.assessment_id: tuple(f"KNOWLEDGE_PROJECTION_UNAVAILABLE:{ref}"
                                     for ref in row.proposal.knowledge_refs
                                     if ref not in verified_knowledge)
            for row in checkpoint.records
        }
        for row in checkpoint.records:
            if (
                row.argument and row.argument.subject_revision is not None
                and not state.interpretation_is_current(
                    row.argument.subject_ref, row.argument.subject_revision,
                )
            ):
                basis_issues[row.assessment_id] += ("VERIFICATION_SUBJECT_REVISION_CHANGED",)
        rebuilt = replace(
            context, scope_revision=scope.revision,
            assignment_applicable=assignment_current,
            spans=spans, evidence=scoped_evidence, interpretations=interpretations,
            absence_domains={
                ref: domain for ref in scoped_evidence
                if (domain := observed_absence_domain(evidence[ref])) is not None
            },
            findings=tuple((claim, finding) for claim, finding in scoped_findings
                           if set(finding.evidence_refs) <= scoped_evidence.keys()),
            observation_times={ref: observations[ref].collected_at for ref in origins},
            observation_epochs={ref: (epochs.config_epoch, epochs.state_epoch) for ref in origins}
            if epochs else {},
            material_issues=issues, assessment_issues=basis_issues,
        )
        before = perf_counter()
        result = project_assessment(
            assignment, checkpoint.records, rebuilt, checkpoint.goal_analysis, checkpoint.cognition,
        )
        aggregate_seconds += perf_counter() - before
        current_spans.update(spans)
        if assignment_current:
            projections[result.goal_id] = result
        stop = report.investigation.assessment_stop if report and report.investigation else None
        reasons: list[str] = []
        if stop is not None and historical_result is not None:
            if stop.kind == "RESOURCE":
                if any(available.get(key, 0) > previous
                       for key, previous in checkpoint.available_resources.items()):
                    reasons.append("CASE_RESOURCES_INCREASED")
            else:
                baseline = {
                    _observed_material(source) for origin, source in observations.items()
                    if origin in checkpoint.visible_observation_refs
                    or source.collected_at <= checkpoint.committed_at
                }
                new_material = any(
                    source.request is not None and source.collected_at > checkpoint.committed_at
                    and host.permits_observation(assignment, source.request)
                    and _observed_material(source) not in baseline
                    and observation_issue(origin, horizon) is None
                    for origin, source in observations.items()
                )
                if result.status != historical_result.status or new_material:
                    reasons.append("ASSESSMENT_MATERIAL_CHANGED")
        projected.append({
            "assessment": result.model_dump(mode="json"),
            "goal_analysis_history": [row.model_dump(mode="json") for row in (
                checkpoint.goal_analysis_history
                or ((checkpoint.goal_analysis,) if checkpoint.goal_analysis else ())
            )],
            "historical_status": historical_result.status if historical_result else None,
            "assignment_termination": report.stop_reason if report else checkpoint.termination,
            "hypothesis_refs": list(assignment.goal.hypothesis_refs),
            "binding_current": assignment_current and hypothesis_binding_current,
            "historical_stop": stop.model_dump(mode="json") if stop else None,
            "reopen_reasons": reasons,
            "feedback_reusable": bool(stop and not reasons and assignment_current
                                      and hypothesis_binding_current and epochs_known and epochs == checkpoint.epochs
                                      and result == historical_result),
        })
    material_seconds = perf_counter() - material_started - aggregate_seconds
    graph_started = perf_counter()
    terminal_findings = frozenset(
        ref for ref, (_, row) in current_findings.items()
        if row.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
    )

    def question_basis_current(ref: str) -> bool:
        if (record := assessments.get(ref)) is not None:
            result = projections.get(record.goal_id)
            return (
                record.direct_goal_answer and result is not None
                and result.status in {"SUPPORTED", "REFUTED"}
                and ref in result.basis_assessment_refs
            )
        if ref in terminal_findings:
            return True
        receipt = general_receipts.get(ref)
        span = all_spans.get(ref)
        if receipt is None and span is None:
            return evidence_issue(ref, freshness_seconds) is None
        if not allow_raw:
            return False
        material = receipt if receipt is not None else span.model_dump(mode="json")
        origin = material["observation_id"]
        if not isinstance(origin, str) or observation_issue(origin, freshness_seconds):
            return False
        source = observations[origin]
        if source.status.value != "SUCCEEDED" or material["stream"] != "stdout":
            return False
        blob = next((row for row in source.raw_output_refs if row.stream == "stdout"), None)
        start, end = material["start_byte"], material["end_byte"]
        if blob is None or blob.digest != material["blob_digest"] or (
            type(start) is not int or type(end) is not int
        ):
            return False
        try:
            return sha256(archive.read_range(
                blob.digest, blob.captured_bytes, start, end,
            ).data).hexdigest() == material["slice_digest"]
        except RawOutputError:
            return False

    interpretation_rows = state.interpretations()
    interpretation_versions = {}
    for row in interpretation_rows:
        if state.interpretation_is_current(row["ref"], row["revision"], question_basis_current):
            interpretation_versions[row["ref"]] = row["revision"]
    current_interpretations = set(interpretation_versions.items())

    state.refresh_question_answers(question_basis_current)
    summary = state.summary()
    pins_by_hypothesis = topology_citation_pins(events)
    current_structure = {}
    if (pins_by_hypothesis or state.has_cognition or independent_reports) and epochs is not None and epochs_known:
        delivered_windows = {
            f"receipt:{payload['receipt_id']}": payload
            for event in events if event.get("kind") == "evidence_window_delivered"
            and isinstance(payload := event.get("payload"), dict)
            and payload.get("substantive") is True and isinstance(payload.get("receipt_id"), str)
        }

        def raw_material(ref: str) -> str | None:
            if not allow_raw:
                return None
            span = all_spans.get(ref)
            material = span.model_dump(mode="json") if span else delivered_windows.get(ref)
            if material is None:
                record = evidence.get(ref)
                return record.observation_id if record and (
                    evidence_issue(ref, freshness_seconds, open_assessment=state.has_cognition) is None
                ) else None
            origin = material.get("observation_id")
            if not isinstance(origin, str) or observation_issue(origin, freshness_seconds):
                return None
            if tx.invalidations(case_id, f"ev:{origin}:raw-cli") or material.get("stream") != "stdout":
                return None
            blob = next((row for row in observations[origin].raw_output_refs
                         if row.stream == "stdout" and row.digest == material.get("blob_digest")), None)
            start, end = material.get("start_byte"), material.get("end_byte")
            if blob is None or type(start) is not int or type(end) is not int:
                return None
            try:
                data = archive.read_range(blob.digest, blob.captured_bytes, start, end).data
                return origin if sha256(data).hexdigest() == material.get("slice_digest") else None
            except RawOutputError:
                return None

        current_structure = select_topology(
            topology=tx.topology(case_id), observations=tuple(observations.values()),
            ledger=ledger, capabilities=containerlab_capabilities(), epochs=epochs,
            inventories=tx.inventories(case_id), devices=scope.observation_targets,
            permits=lambda row: observation_issue(row.observation_id, freshness_seconds) is None,
            invalidations=ledger.invalidations, raw_material=raw_material,
        ).citation_basis()

    def cognition_material(ref: str, field: str) -> str:
        if topology_ref(ref) and ref in current_structure:
            return topology_version(current_structure[ref])
        if ref.startswith(("span:", "receipt:")) and epochs_known and raw_material(ref):
            return ref
        if (row := evidence.get(ref)) is not None and evidence_issue(
            ref, freshness_seconds, open_assessment=True,
        ) is None:
            return evidence_pin(row)
        raise ContractViolation(f"COGNITION_MATERIAL_UNAVAILABLE: {field}")

    def hypothesis_report(ref, subject, directional):
        return hypothesis_report_pin(
            independent_reports.get(ref), ref, subject, case_id=case_id, state=state,
            scope_revision=scope.revision, task_revision=case.task.revision,
            material=cognition_material, delivered=history_valid and ref in delivered_reports,
            directional=directional,
        )

    hypothesis_rows = []
    for row in summary.hypotheses:
        pins = dict(state._hypotheses[row.ref].current.interpretation_revisions)
        hypothesis_rows.append(project_hypothesis_basis(row, lambda ref, pins=pins: (
            ref in current_findings
            or (ref in current_structure
                and current_structure[ref] == pins_by_hypothesis.get(row.ref, {}).get(ref))
            or ((record := assessments.get(ref)) is not None
                and (projected := projections.get(record.goal_id)) is not None
                and ref in projected.applicable_assessment_refs)
            or (ref in interpretation_versions and pins.get(ref) == interpretation_versions[ref])
            or (question_basis_current(ref) if ref in all_spans
                else evidence_issue(ref, freshness_seconds, open_assessment=True) is None)
        )).model_dump(mode="json"))
    graph = build_explanation_graph(
        case_id=case_id, revision=scope.revision,
        evidence_version=evidence_version(
            epochs or ContextEpochs(),
            (row for ref, row in evidence.items()
             if evidence_issue(ref, freshness_seconds) is None),
        ),
        hypotheses=hypothesis_rows,
        symptoms=case.task.goal.symptoms,
        critical_unknowns=[row.model_dump(mode="json") for row in summary.critical_unknowns],
        findings=[
            {**finding.model_dump(mode="json"),
             "epoch_match": "MATCH" if ref in current_findings else "MISMATCH",
             "applicability": "CURRENT" if ref in current_findings else "HISTORICAL"}
            for ref, finding in findings.items()
        ],
        evidence=[row.model_dump(mode="json") for row in historical],
        spans=[row.model_dump(mode="json") for row in all_spans.values()],
        interpretations=[
            row for row in interpretation_rows
            if (row["ref"], row["revision"]) in current_interpretations
        ],
        knowledge_slices=[
            item.slice.model_dump(mode="json")
            for item in {item.ref: item for item in knowledge.values()}.values()
        ],
        observations=[row.model_dump(mode="json") for row in observations.values()],
        assessment_records=assessments.values(),
        verification_cognition=(
            row for checkpoint, _ in history.values() for row in checkpoint.cognition
            if all(
                ref in current_spans or ref in current_findings
                or evidence_issue(ref, freshness_seconds, open_assessment=True) is None
                for ref in row.field_basis_refs
            )
        ),
        open_assessments=projected,
        interpretation_history=state.interpretation_history.values(),
        current_interpretations=frozenset(current_interpretations),
        assessment_interpretation_revisions={
            row.assessment_id: checkpoint.interpretation_revisions
            for checkpoint, _ in history.values() for row in checkpoint.records
        },
        finding_claims={
            ref: claim for checkpoint, _ in history.values()
            for ref, claim in checkpoint.finding_claims.items() if ref in findings
        },
    )
    verified = {
        ref: {"claim": claim.model_dump(mode="json"), **finding.model_dump(mode="json"),
              "applicability": "CURRENT"}
        for ref, (claim, finding) in current_findings.items()
        if finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
    }
    return {
        "epistemic_state": {**summary.model_dump(mode="json"), "hypotheses": hypothesis_rows},
        "candidate_localizations": {
            row["ref"]: row["most_specific_localization"] for row in hypothesis_rows
            if row["most_specific_localization"] and row["explanation_status"] != "CONTRADICTED"
        },
        "open_critical_unknowns": [
            row.model_dump(mode="json") for row in summary.critical_unknowns
            if row.disposition == "OPEN"
        ],
        "interpretation_history": [
            interpretation_json(row) for row in state.interpretation_history.values()
        ],
        "supporting_spans": [
            all_spans[ref].model_dump(mode="json") for ref in sorted(current_spans)
        ],
        "candidate_interpretations": [
            row for row in interpretation_rows
            if (row["ref"], row["revision"]) in current_interpretations
        ],
        "verification_reports": [
            {
                **report_wire(report),
                "delivered": report.report_ref in delivered_reports,
                "applicable": history_valid and report_is_current(
                    report, state, scope.revision, case.task.revision, cognition_material,
                ),
            }
            for report in independent_reports.values()
        ],
        "open_assessments": projected,
        "verified_claims": verified,
        "finding_applicability": {
            ref: "CURRENT" if ref in current_findings else "HISTORICAL" for ref in findings
        },
        "history_limitations": limitations,
        "explanation_graph": graph.model_dump(mode="json"),
        **({"cognition_graph": cognition_view(state, cognition_material, bounded=False, resolve_report=hypothesis_report)}
           if state.has_cognition else {}),
        "metrics": {
            "history_seconds": authority_seconds, "material_recheck_seconds": material_seconds,
            "aggregate_seconds": aggregate_seconds, "graph_seconds": perf_counter() - graph_started,
            "recovery_seconds": perf_counter() - started, "reaggregations": len(projected),
            "affected_assessments": sum(
                len(row["assessment"]["excluded_assessments"]) for row in projected
            ),
            "current_spans": len(current_spans), "current_findings": len(current_findings),
            "reopened_goals": sum(bool(row["reopen_reasons"]) for row in projected),
            "reusable_feedback": sum(row["feedback_reusable"] for row in projected),
            "device_reads": 0, "llm_calls": 0,
        },
    }
