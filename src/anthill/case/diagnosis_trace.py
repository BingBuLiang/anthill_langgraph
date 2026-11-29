"""Append-only trace for one diagnosis execution, including attempted model calls."""

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from subprocess import DEVNULL, SubprocessError, check_output

from pydantic import JsonValue, TypeAdapter

from anthill.case.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation


def runtime_source_identity() -> dict[str, JsonValue]:
    """Fingerprint the loaded source tree, including edits Git has not committed."""
    package = Path(__file__).resolve().parents[1]
    root = package.parents[1]
    git_head = None
    git_dirty = None
    try:
        repository = Path(check_output(
            ["git", "rev-parse", "--show-toplevel"], cwd=root, timeout=2,
            stderr=DEVNULL, text=True,
        ).strip()).resolve()
        if repository == root:
            git_head = check_output(
                ["git", "rev-parse", "HEAD"], cwd=root, timeout=2, stderr=DEVNULL, text=True,
            ).strip()
            git_dirty = bool(check_output(
                ["git", "status", "--porcelain", "--untracked-files=normal"],
                cwd=root, timeout=2, stderr=DEVNULL,
            ))
    except (OSError, SubprocessError):
        pass
    digests = {}
    for name, directory, extensions in (
        ("package", package, {".py", ".md", ".yaml", ".json"}),
        ("checkers", package / "verification" / "checkers", {".py"}),
    ):
        digest = sha256()
        try:
            for file in sorted(directory.rglob("*")):
                if file.suffix in extensions and file.is_file():
                    digest.update(file.relative_to(directory).as_posix().encode() + b"\0")
                    digest.update(sha256(file.read_bytes()).digest())
            digests[f"{name}_sha256"] = digest.hexdigest()
        except OSError:
            digests[f"{name}_sha256"] = None
    return {
        "commit": git_head, "dirty": git_dirty, **digests,
        "environment_reproducible": False,
    }


def derive_trace_action_tag(kind: str, payload: dict[str, JsonValue]) -> str | None:
    """Classify only actions and states explicitly recorded by the Host."""
    if kind == "scoping_started":
        return "SCOPING.PLAN_SCOPE"
    if kind == "scoping_read_admitted":
        return "SCOPING.EXPLORE_EVIDENCE"
    if kind == "scoping_turn":
        action = payload.get("action")
        if action in ("READ_NETWORK", "READ_CLI", "INSPECT_EVIDENCE"):
            return "SCOPING.EXPLORE_EVIDENCE"
        return None
    if kind == "diagnosis_correction":
        return "DIAGNOSIS.RECOVER"
    if kind == "diagnosis_stopped":
        return "DIAGNOSIS.ABSTAIN" if payload.get("status") == "ABSTAINED" else None
    if kind != "diagnosis_turn":
        return None

    action = payload.get("action")
    if isinstance(action, dict):
        action = action.get("kind")
    if not isinstance(action, str):
        action = payload.get("next_action")
    decision = payload.get("decision")
    if action == "CONCLUDE" or decision == "CONCLUDE":
        return "DIAGNOSIS.CONCLUDE"
    if action == "ABSTAIN" or decision == "ABSTAIN":
        return "DIAGNOSIS.ABSTAIN"
    if action in ("READ_NETWORK", "READ_CLI", "INSPECT_EVIDENCE"):
        return "DIAGNOSIS.EXPLORE_EVIDENCE"
    if action in ("DELEGATE_SCOPING", "REVISE_SCOPE", "LOAD_SKILL"):
        return "DIAGNOSIS.ANALYZE_EVIDENCE"
    return None


class DiagnosisTrace:
    def __init__(
        self, case_id: str, store: SQLiteDomainStore | None, *, trace_action_tags: bool = False,
    ) -> None:
        self.case_id = case_id
        self.store = store
        self.trace_action_tags = trace_action_tags
        self.events: list[dict[str, JsonValue]] = []

    def record(self, kind: str, model: StrictModel) -> None:
        self.append(kind, model.model_dump(mode="json"))

    def append(
        self,
        kind: str,
        payload: dict[str, JsonValue],
        *,
        commit: Callable[[DomainTransaction], None] | None = None,
        completion: CaseRecord | None = None,
        authority: dict[str, JsonValue] | None = None,
    ) -> None:
        entry: dict[str, JsonValue] = {
            "kind": kind,
            "recorded_at": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        if self.trace_action_tags:
            action_tag = derive_trace_action_tag(kind, payload)
            if action_tag is not None:
                entry["action_tag"] = action_tag
        if authority is not None:
            entry["epistemic_commit"] = authority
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
                if completion is None:
                    tx.append_diagnosis_event(self.case_id, len(self.events) + 1, entry)
                else:
                    tx.complete(completion, completion.revision - 1,
                                sequence=len(self.events) + 1, audit=entry)
        self.events.append(entry)


def recover_diagnosis_trace(
    store: SQLiteDomainStore, case_id: str, *,
    project: Callable[
        [DomainTransaction, CaseRecord, tuple[dict[str, JsonValue], ...]],
        dict[str, JsonValue],
    ] | None = None,
) -> dict[str, JsonValue]:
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
        result = case.diagnosis_result if case else None
        active = {row.evidence_id: row.version for row in tx.evidence(case_id)}
        invalid_result_refs: list[JsonValue] = [
            ref for ref, version in result.evidence_versions.items() if active.get(ref) != version
        ] if result else []
        findings = tx.findings(case_id)
        if result:
            invalid_result_refs.extend(sorted(
                set(result.finding_refs) - {row.finding_id for row in findings}
            ))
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
        terminal_event = next(
            (event.get("payload") for event in reversed(events)
             if event.get("kind") in {"diagnosis_stopped", "diagnosis_failed"}),
            None,
        )
        partial = (
            TypeAdapter(JsonValue).validate_python(terminal_event.get("partial_diagnosis"))
            if isinstance(terminal_event, dict) else None
        )
        reason = terminal_event.get("reason") if isinstance(terminal_event, dict) else None
        rendered = None
        if case and result:
            rendered = render_diagnosis_result(result, case.task.output_spec, case.task)
        elif case and isinstance(reason, str):
            rendered = render_diagnosis_stop(
                case.status, reason, partial if isinstance(partial, dict) else {},
            )
        projection = project(tx, case, events) if case is not None and project else None
        current_partial = None
        if case is not None and case.status is CaseStatus.ABSTAINED and projection is not None:
            verified = projection["verified_claims"]
            current_partial = {}
            if isinstance(partial, dict):
                for key in (
                    "decision_stop_code", "follow_up",
                    "blocking_unknown_refs", "competing_hypotheses",
                ):
                    current_partial[key] = partial.get(key)
            current_partial.update(
                open_assessments=projection["open_assessments"],
                verified_claims=list(verified) if isinstance(verified, dict) else [],
                verified_claim_details=(
                    list(verified.values()) if isinstance(verified, dict) else []
                ),
                current_findings={
                    ref: item["assertion_truth"] for ref, item in verified.items()
                    if isinstance(item, dict)
                } if isinstance(verified, dict) else {},
                candidate_interpretations=projection["candidate_interpretations"],
                supporting_spans=projection["supporting_spans"],
                candidate_localizations=projection["candidate_localizations"],
                open_critical_unknowns=projection["open_critical_unknowns"],
            )
            if isinstance(reason, str):
                rendered = render_diagnosis_stop(case.status, reason, current_partial)
        current_fields: dict[str, JsonValue] = {}
        if projection is not None:
            current_fields = {
                "current_epistemic": projection,
                "current_partial_diagnosis": current_partial,
            }
            if result is not None:
                current_fields["historical_rendered_answer"] = rendered
                rendered = None
                verified = projection["verified_claims"]
                if isinstance(verified, dict):
                    invalid_result_refs.extend(sorted(
                        ref for ref in result.finding_refs
                        if ref not in verified and ref not in invalid_result_refs
                    ))
        return {
            **current_fields,
            "case_id": case_id,
            "case": case.model_dump(mode="json") if case else None,
            "checkpoint_status": (
                "COMPLETE" if case and case.status in {
                    CaseStatus.COMPLETED, CaseStatus.ABSTAINED, CaseStatus.FAILED,
                } else "INCOMPLETE"
            ),
            "diagnosis_result": result.model_dump(mode="json") if result else None,
            "rendered_answer": rendered,
            "partial_diagnosis": partial,
            "result_applicability": (
                "INVALIDATED" if invalid_result_refs else "HISTORICAL_NETWORK_STATE_UNCHECKED"
            ) if result else None,
            "invalid_result_refs": invalid_result_refs,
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
            "findings": [item.model_dump(mode="json") for item in findings],
        }
