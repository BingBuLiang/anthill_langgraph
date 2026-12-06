"""Track material progress and stalled investigative actions."""

from collections.abc import Callable
from dataclasses import dataclass, field
from json import dumps

from pydantic import JsonValue

from anthill.case.context_pack import _epoch_match
from anthill.case.orchestration.session import DiagnosisSession
from anthill.contracts.context_pack import EpistemicStateSummary, EpochMatch
from anthill.contracts.enums import (
    BudgetResource,
    ObservationStatus,
)
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.scoping import (
    RelationApplicability,
)
from anthill.network.topology_query import TopologySelection
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS

MAX_NO_PROGRESS = 3


@dataclass
class ProgressAndStallTracker:
    session: DiagnosisSession
    relation_projection: Callable[[], TopologySelection]
    stalled_actions: dict[tuple[str, str], dict[str, JsonValue]] = field(default_factory=dict)
    stalled_devices: tuple[str, ...] = ()
    consecutive_stalls: int = 0
    no_progress: int = 0
    pending_evidence_progress: bool = False
    # The Assignment outcome is kept until final preparation determines whether
    # this GDA request can carry any new receiver-owned material.
    verification_settlement: Callable[..., None] | None = None
    pending_metadata_delivery: bool = False
    known_gaps: set[tuple[int, str]] = field(default_factory=set)
    known_formal_results: set[tuple[object, ...]] = field(default_factory=set)
    known_context: set[tuple[str, str]] = field(default_factory=set)
    known_knowledge: set[tuple[object, ...]] = field(default_factory=set)
    replanning_used: bool = False
    round_invocation: str | None = None
    last_round: dict[str, JsonValue] = field(default_factory=dict)

    def stall_scope(self) -> str:
        session = self.session
        return dumps(
            [session.case.task.revision, session.scope.revision,
             session.epochs.config_epoch, session.epochs.state_epoch]
        )

    def stall_key(self, identity: dict[str, JsonValue]) -> tuple[str, str]:
        return self.stall_scope(), dumps(identity, sort_keys=True)

    def activity_devices(self, identity: dict[str, JsonValue]) -> tuple[str, ...]:
        session = self.session
        ids = identity.get("observation_ids")
        device = identity.get("device")
        return (
            (device,)
            if isinstance(device, str)
            else tuple(
                sorted(
                    {
                        obs.device
                        for obs in session.committed_observations
                        if isinstance(ids, list) and obs.observation_id in ids
                    }
                )
            )
        )

    def note_stall(self, identity: dict[str, JsonValue], reason: str) -> dict[str, JsonValue]:
        session = self.session
        devices = self.activity_devices(identity)
        self.consecutive_stalls = (
            self.consecutive_stalls + 1 if devices == self.stalled_devices else 1
        )
        self.stalled_devices = devices
        record = self.stalled_actions.setdefault(
            self.stall_key(identity),
            {"request": identity, "reason": reason},
        )
        session.trace.append(
            "diagnosis_investigation_stalled",
            {
                **record,
                "devices": list(devices),
                "consecutive_stalls": self.consecutive_stalls,
            },
        )
        return record

    def stall_alternatives(self) -> list[str]:
        session = self.session
        if self.consecutive_stalls < 2 or not self.stalled_devices:
            return []
        return sorted(
            (session.case.task.readable_devices & session.scope.observation_targets)
            - set(self.stalled_devices),
        )

    def stall_guidance(self) -> str:
        if self.stall_alternatives():
            return (
                "Stop retrying these devices. Switch to an authorized alternative on the "
                "investigated path, such as an evidence-backed next hop. If none is relevant, "
                "report the gap and use ABSTAIN when it blocks the diagnosis."
            )
        return (
            "Do not retry the listed actions. Use a different authorized device or a new read, "
            "search term, or archive window that can answer the remaining question. "
            "If evidence identifies a next hop outside the current scope, propose a scope revision."
        )

    def trusted_context(
        self, *,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        relations: TopologySelection | None = None,
    ) -> set[tuple[str, str]]:
        session = self.session
        observations = {
            row.observation_id: row for row in session.committed_observations
            if session.scope.observes(row.device)
            and row.status is ObservationStatus.SUCCEEDED
            and (permitted or session.permits_relation_source)(row)
        }
        projection = self.relation_projection() if relations is None else relations
        return {
            (
                "object",
                dumps(
                    [
                        item.subject_key,
                        item.fact,
                        item.coverage.model_dump(mode="json"),
                        item.version.config_epoch,
                        item.version.state_epoch,
                    ],
                    sort_keys=True,
                ),
            )
            for item in session.ledger.active_for_case(session.case.case_id)
            if item.observation_id in observations
            and item.fact.get("kind") not in (ROUTE_PROJECTION_KINDS | {"raw_cli"})
            and _epoch_match(item.version, session.epochs) is EpochMatch.MATCH
        } | {
            ("relation", dumps([
                group.summary.id, group.summary.attributes,
                group.summary.source_object.model_dump(mode="json"),
                group.summary.target_object.model_dump(mode="json"),
            ], sort_keys=True))
            for group in projection.edges
            if any(
                row.source.applicability is RelationApplicability.CURRENT
                and row.source.observation_refs for row in group.rows
            )
        } | {
            ("node", dumps([node.id, node.attributes], sort_keys=True))
            for node in projection.nodes if node.attributes
        } | {
            ("archive", dumps([row.device, row.operation, row.request.scope.model_dump(mode="json"),
                               row.request.args, ref.digest], sort_keys=True))
            for row in observations.values()
            if row.request is not None and row.initiator != "diagnosis.verifier"
            and session.allow_model_raw_output
            and row.normalization_error is None
            and all(expected is None or row.payload.get(name) == expected
                    for name, expected in session.epochs.model_dump().items())
            for ref in row.raw_output_refs
            if ref.stream == "stdout" and ref.capture_complete is True
            and not ref.truncated and ref.captured_bytes
        }

    @staticmethod
    def committed_revisions(
        before: EpistemicStateSummary, after: EpistemicStateSummary,
        interpretations: tuple[dict, ...] = (),
    ) -> set[tuple[object, ...]]:
        old_questions = {row.ref: row for row in before.critical_unknowns}
        old_hypotheses = {row.ref: row for row in before.hypotheses}
        mechanisms = {row.ref: " ".join(row.mechanism.split()) for row in after.hypotheses}
        changes: set[tuple[object, ...]] = {
            ("hypothesis_basis", " ".join(row.mechanism.split()), direction, ref)
            for row in after.hypotheses
            for direction, entries in (("support", row.supports), ("conflict", row.conflicts))
            for item in entries for ref in item.basis_ids
            if ref not in row.unavailable_assessment_basis
        }
        changes.update(
            ("hypothesis_mechanism", mechanisms[row.ref], tuple(sorted(row.fault_targets)))
            for row in after.hypotheses if row.ref not in old_hypotheses
        )
        changes.update(
            ("competitor", *sorted((mechanisms[row.ref], mechanisms[ref])))
            for row in after.hypotheses for ref in row.alternative_to
            if ref in mechanisms
        )
        changes.update(
            ("question", " ".join(row.question.split()), row.disposition,
             " ".join((row.answer or "").split()), tuple(sorted(row.answer_basis_refs)))
            for row in after.critical_unknowns
            if old_questions.get(row.ref) != row
        )
        changes.update(
            ("hypothesis_revision", mechanisms[row.ref],
             tuple(sorted(row.fault_targets)), row.investigation_priority,
             tuple(sorted(" ".join(value.split()) for value in row.unresolved_preconditions)),
             tuple(sorted(row.necessary_unknown_refs)))
            for row in after.hypotheses
            if (old := old_hypotheses.get(row.ref)) is not None
            and (row.mechanism, row.fault_targets, row.investigation_priority,
                 row.unresolved_preconditions, row.necessary_unknown_refs)
            != (old.mechanism, old.fault_targets, old.investigation_priority,
                old.unresolved_preconditions, old.necessary_unknown_refs)
        )
        changes.update(
            ("interpretation", row["kind"], " ".join(row["claim_text"].split()),
             *(tuple(sorted(row[field])) for field in (
                 "target_objects", "span_refs", "evidence_refs", "depends_on_interpretations",
             )))
            for row in interpretations
        )
        return changes

    def record_progress(
        self,
        *,
        scope_changed: bool = False,
        new_material: bool = False,
        capability_gaps: tuple[str, ...] = (),
        formal_result_key: tuple[object, ...] | None = None,
        committed_knowledge: set[tuple[object, ...]] | None = None,
        confirmed_coverage_bytes: int = 0,
        verification_handoff: bool = False,
        new_observation: bool = False,
        new_skill_context: bool = False,
        outcome: str = "SCOPE_REVIEW",
    ) -> None:
        session = self.session
        trusted = self.trusted_context()
        gaps = {(session.case.task.revision, gap) for gap in capability_gaps}
        knowledge = committed_knowledge or set()
        new_context = trusted - self.known_context
        changes: list[JsonValue] = [
            code
            for code, changed in (
                ("NEW_EVIDENCE_ACCESS", new_material or confirmed_coverage_bytes > 0),
                ("NEW_OBSERVATION", new_observation),
                ("NEW_SKILL_CONTEXT", new_skill_context),
                ("FIRST_VERIFICATION_HANDOFF", verification_handoff),
                ("NEW_TRUSTED_CONTEXT", bool(new_context)),
                ("NEW_STRUCTURE", any(kind == "relation" for kind, _ in new_context)),
                ("NEW_COMMITTED_KNOWLEDGE", bool(knowledge - self.known_knowledge)),
                (
                    "FORMAL_RESULT_AVAILABLE",
                    formal_result_key is not None
                    and formal_result_key not in self.known_formal_results,
                ),
                ("NEW_CAPABILITY_GAP", bool(gaps - self.known_gaps)),
            )
            if changed
        ]
        if outcome != "INVALID_REFERENCE":
            self.no_progress = 0 if changes or scope_changed else self.no_progress + 1
        self.known_context.update(trusted)
        self.known_knowledge.update(knowledge)
        if formal_result_key is not None:
            self.known_formal_results.add(formal_result_key)
        self.known_gaps.update(gaps)
        self.last_round = {
            "invocation": self.round_invocation,
            "outcome": outcome, "changes": changes, "scope_changed": scope_changed,
            "new_observations": int(new_observation),
            "new_confirmed_coverage_bytes": confirmed_coverage_bytes,
            "consecutive_no_progress": self.no_progress,
        }
        session.trace.append("diagnosis_progress", self.last_round)

    def hard_stop(self) -> str | None:
        session = self.session
        if session.archive_failed:
            return "RAW_OUTPUT_ARCHIVE_FAILED"
        if all(
            session.budget.available(resource) == 0
            for resource in (
                BudgetResource.VERIFY_STEP,
                BudgetResource.NETWORK_READ,
                BudgetResource.SCOPE_PIVOT,
                BudgetResource.EVIDENCE_ACCESS,
            )
        ):
            return "INVESTIGATION_BUDGET_EXHAUSTED"
        return None

    def required_stop(self) -> str | None:
        return self.hard_stop() or ("NO_PROGRESS" if self.no_progress >= MAX_NO_PROGRESS else None)

    def begin_replanning(self, paths: list[str], invocation: str) -> bool:
        if self.replanning_used or not paths:
            return False
        self.replanning_used = True
        self.session.trace.append("diagnosis_replanning", {
            "invocation": invocation,
            "reason": "NO_PROGRESS", "consecutive_no_progress": self.no_progress,
            "conditional_paths": list[JsonValue](paths),
        })
        return True
