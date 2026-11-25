"""Append-only trace for one diagnosis execution, including attempted model calls."""

from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import JsonValue

from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.base import StrictModel
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation


class DiagnosisTrace:
    def __init__(self, case_id: str, store: SQLiteDomainStore | None) -> None:
        self.case_id = case_id
        self.store = store
        self.events: list[dict[str, JsonValue]] = []

    def record(self, kind: str, model: StrictModel) -> None:
        self.append(kind, model.model_dump(mode="json"))

    def append(
        self,
        kind: str,
        payload: dict[str, JsonValue],
        *,
        commit: Callable[[DomainTransaction], None] | None = None,
    ) -> None:
        entry: dict[str, JsonValue] = {
            "kind": kind,
            "recorded_at": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        if self.store is not None:
            with self.store.transaction() as tx:
                if kind == "diagnosis_started":
                    try:
                        tx.get(self.case_id)
                    except KeyError:
                        pass
                    else:
                        raise ContractViolation(f"CASE_ALREADY_EXISTS: {self.case_id}")
                if commit is not None:
                    commit(tx)
                tx.append_diagnosis_event(self.case_id, len(self.events) + 1, entry)
        self.events.append(entry)


def recover_diagnosis_trace(store: SQLiteDomainStore, case_id: str) -> dict[str, JsonValue]:
    """Recover committed materials and pending leases in one SQLite read snapshot."""
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(case_id)
        if not events:
            raise ContractViolation(f"DIAGNOSIS_TRACE_NOT_FOUND: {case_id}")
        try:
            case = tx.get(case_id)
        except KeyError:
            case = None
        obligations = {}
        for event in events:
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            rows = payload.get("obligations", [])
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and isinstance(ref := row.get("obligation_id"), str):
                        obligations[ref] = row
        evidence = tx.evidence(case_id, include_invalid=True)
        budgets: dict[str, JsonValue] = {}
        for stage in ("DISCOVERY", "VERIFICATION"):
            try:
                revision, budget = tx.budget(case_id, stage)
            except KeyError:
                continue
            budgets[stage] = {
                "revision": revision,
                "limits": {key.value: value for key, value in budget.limits.items()},
                "used": {key.value: value for key, value in budget.used.items()},
                "pending_leases": {
                    lease: {key.value: value for key, value in quota.items()}
                    for lease, quota in budget.reservations.items()
                },
            }
        return {
            "case_id": case_id,
            "case": case.model_dump(mode="json") if case else None,
            "checkpoint_status": (
                "COMPLETE" if case and case.status is CaseStatus.ABSTAINED else "INCOMPLETE"
            ),
            "budgets": budgets,
            "diagnosis_admission": next(
                (event["payload"] for event in reversed(events)
                 if event["kind"] == "diagnosis_correction"),
                None,
            ),
            "hypothesis_state": next(
                (
                    event["payload"]
                    for event in reversed(events)
                    if event["kind"] == "diagnosis_turn"
                ),
                None,
            ),
            "events": list(events),
            "verification_obligations": list(obligations.values()),
            "discovery_rounds": [
                item.model_dump(mode="json") for item in tx.discovery_rounds(case_id)
            ],
            "discovery_events": [
                item.model_dump(mode="json") for item in tx.discovery_events(case_id)
            ],
            "observations": [obs.model_dump(mode="json") for obs in tx.observations(case_id)],
            "evidence": [record.model_dump(mode="json") for record in evidence],
            "evidence_invalidations": [
                event.model_dump(mode="json")
                for record in evidence
                for event in tx.invalidations(case_id, record.evidence_id)
            ],
            "findings": [item.model_dump(mode="json") for item in tx.findings(case_id)],
        }
