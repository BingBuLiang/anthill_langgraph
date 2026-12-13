"""Track material progress for diagnostics."""

from collections.abc import Callable
from dataclasses import dataclass, field
from json import dumps

from pydantic import JsonValue

from anthill.case.context_pack import _epoch_match
from anthill.case.orchestration.session import DiagnosisSession
from anthill.contracts.context_pack import EpochMatch
from anthill.contracts.enums import (
    BudgetResource,
    ObservationStatus,
)
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.scoping import (
    RelationApplicability,
)
from anthill.network.context import semantic_attributes
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.network.topology_query import TopologySelection



@dataclass
class ProgressAndStallTracker:
    session: DiagnosisSession
    relation_projection: Callable[[], TopologySelection]
    no_progress: int = 0
    pending_evidence_progress: bool = False
    # The Assignment outcome is kept until final preparation determines whether
    # this GDA request can carry any new receiver-owned material.
    verification_settlement: Callable[..., None] | None = None
    pending_metadata_delivery: bool = False
    known_gaps: set[tuple[int, str]] = field(default_factory=set)
    known_context: set[tuple[str, str]] = field(default_factory=set)
    known_knowledge: set[tuple[object, ...]] = field(default_factory=set)
    round_invocation: str | None = None
    last_round: dict[str, JsonValue] = field(default_factory=dict)

    def trusted_context(
        self, *,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        relations: TopologySelection | None = None,
    ) -> set[tuple[str, str]]:
        session = self.session
        observations = {
            row.observation_id: row for row in session.committed_observations
            if row.status is ObservationStatus.SUCCEEDED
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
            ("node", dumps([node.id, semantic_attributes(node)], sort_keys=True))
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


    def record_progress(
        self,
        *,
        scope_changed: bool = False,
        new_material: bool = False,
        capability_gaps: tuple[str, ...] = (),
        committed_knowledge: set[tuple[object, ...]] | None = None,
        confirmed_coverage_bytes: int = 0,
        verification_handoff: bool = False,
        new_observation: bool = False,
        new_skill_context: bool = False,
        outcome: str = "SCOPE_REVIEW",
        had_error: bool = False,
        freeze: bool = False,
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
                ("NEW_CAPABILITY_GAP", bool(gaps - self.known_gaps)),
            )
            if changed
        ]
        if outcome != "INVALID_REFERENCE":
            if changes or scope_changed:
                self.no_progress = 0
            elif freeze or had_error:
                pass
            else:
                self.no_progress += 1
        self.known_context.update(trusted)
        self.known_knowledge.update(knowledge)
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
            session.budget.remaining(resource) == 0
            for resource in (
                BudgetResource.NETWORK_READ,
                BudgetResource.SCOPE_PIVOT,
                BudgetResource.EVIDENCE_ACCESS,
            )
        ):
            return "INVESTIGATION_BUDGET_EXHAUSTED"
        return None

    def required_stop(self) -> str | None:
        return self.hard_stop()
