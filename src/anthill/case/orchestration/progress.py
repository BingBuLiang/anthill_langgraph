"""Track material progress and stalled investigative actions."""

from collections.abc import Callable
from dataclasses import dataclass, field
from json import dumps

from pydantic import JsonValue

from anthill.case.context_pack import _epoch_match
from anthill.case.orchestration.session import DiagnosisSession
from anthill.contracts.context_pack import EpochMatch
from anthill.contracts.enums import (
    BudgetResource,
)
from anthill.contracts.scoping import (
    RelationApplicability,
)
from anthill.contracts.observations import ObservationRecord
from anthill.network.relation_projection import RelationProjection

MAX_NO_PROGRESS = 3


@dataclass
class ProgressAndStallTracker:
    session: DiagnosisSession
    relation_projection: Callable[[], RelationProjection]
    stalled_actions: dict[tuple[str, str], dict[str, JsonValue]] = field(default_factory=dict)
    stalled_devices: tuple[str, ...] = ()
    consecutive_stalls: int = 0
    no_progress: int = 0
    known_gaps: set[tuple[int, str]] = field(default_factory=set)
    known_formal_results: set[tuple[object, ...]] = field(default_factory=set)
    known_context: set[tuple[str, str]] = field(default_factory=set)

    def stall_scope(self) -> str:
        session = self.session
        return dumps(
            [session.case.task.revision, session.epochs.config_epoch, session.epochs.state_epoch]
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
        relations: RelationProjection | None = None,
    ) -> set[tuple[str, str]]:
        session = self.session
        observation_ids = {
            row.observation_id for row in session.committed_observations
            if (permitted or session.permits_relation_source)(row)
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
            if item.observation_id in observation_ids
            and _epoch_match(item.version, session.epochs) is EpochMatch.MATCH
        } | {
            ("relation", row.record.relation_id)
            for group in projection.groups for row in group.rows
            if row.record is not None
            and row.source.applicability is RelationApplicability.CURRENT
            and _epoch_match(row.record.version_anchor, session.epochs) is EpochMatch.MATCH
        }

    def record_progress(
        self,
        *,
        scope_changed: bool = False,
        new_material: bool = False,
        capability_gaps: tuple[str, ...] = (),
        formal_result_key: tuple[object, ...] | None = None,
        outcome: str = "SCOPE_REVIEW",
    ) -> None:
        session = self.session
        trusted = self.trusted_context()
        gaps = {(session.scope.revision, gap) for gap in capability_gaps}
        changes: list[JsonValue] = [
            code
            for code, changed in (
                ("SCOPE_CHANGED", scope_changed),
                ("NEW_EVIDENCE_ACCESS", new_material),
                ("NEW_TRUSTED_CONTEXT", bool(trusted - self.known_context)),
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
            self.no_progress = 0 if changes else self.no_progress + 1
        self.known_context.update(trusted)
        if formal_result_key is not None:
            self.known_formal_results.add(formal_result_key)
        self.known_gaps.update(gaps)
        session.trace.append(
            "diagnosis_progress",
            {"outcome": outcome, "changes": changes, "consecutive_no_progress": self.no_progress},
        )

    def required_stop(self) -> str | None:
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
        return "NO_PROGRESS" if self.no_progress >= MAX_NO_PROGRESS else None
