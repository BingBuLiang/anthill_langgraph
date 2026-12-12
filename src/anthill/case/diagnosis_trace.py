"""Append-only trace for one diagnosis execution, including attempted model calls."""

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from subprocess import DEVNULL, SubprocessError, check_output

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.case.short_references import CaseReferences
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.diagnosis import DiagnosisDecisionProposal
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
        return "DIAGNOSIS.ABSTAIN" if payload.get("terminal_action") == "ABSTAIN" else None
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
        self.material_refs = CaseReferences(case_id, store)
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
        communication_sources: dict[str, JsonValue] | None = None,
        communication_ref: str | None = None,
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
        if communication_sources is not None:
            entry["communication_sources"] = communication_sources
        if communication_ref is not None:
            entry["communication_ref"] = communication_ref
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


def recover_verification_tasks(
    events: tuple[dict[str, JsonValue], ...],
    budget: BudgetLedger | None,
    projection: dict | None,
) -> list[dict[str, JsonValue]]:
    """Derive interrupted work and recover reports from the existing diagnosis journal."""
    tasks: dict[str, dict] = {}
    assignments: dict[str, str] = {}
    leases: dict[str, str] = {}
    reads: dict[str, tuple[str, dict]] = {}
    delivered: set[str] = set()
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = event["kind"]
        ref = payload.get("assignment_ref")
        goal_id = payload.get("goal_id") or assignments.get(ref)
        if kind == "diagnosis_turn":
            for previous in delivered:
                tasks[previous]["parent_resumed"] = True
            delivered.clear()
            if isinstance(accepted := payload.get("verification_goal_id"), str):
                tasks[accepted] = {
                    "goal_id": accepted,
                    "request": payload.get("verification_goal"),
                    "state": "ACCEPTED",
                }
        elif kind == "verification_assignment":
            goal = payload.get("goal")
            if not isinstance(goal, dict) or not isinstance(ref, str):
                continue
            goal_id = goal["goal_id"]
            assignments[ref] = goal_id
            leases[goal_id] = payload["budget"]["lease_ref"]
            tasks.setdefault(goal_id, {"goal_id": goal_id, "request": goal}).update(
                assignment_ref=ref, state="ISSUED",
            )
        elif kind in {"verification_read_dispatching", "verification_read_returned"}:
            if isinstance(goal_id, str) and isinstance(request_id := payload.get("request_id"), str):
                reads[request_id] = (goal_id, {
                    **payload,
                    "state": "RETURNED_UNCOMMITTED" if kind == "verification_read_returned"
                    else "DISPATCH_UNCONFIRMED",
                })
        elif kind in {"verification_read", "scoping_read"}:
            request = payload.get("request")
            if isinstance(request, dict):
                reads.pop(request.get("request_id"), None)
        elif isinstance(goal_id, str):
            task = tasks.setdefault(goal_id, {"goal_id": goal_id})
            if kind == "verification_started":
                task["state"] = "INTERRUPTED"
                task["started"] = True
            elif kind == "verification_interrupted":
                task.update(state="INTERRUPTED", interruption=payload.get("reason_code"))
            elif kind == "verification_report":
                task.update(
                    state="BLOCKED" if payload.get("execution_outcome") == "BLOCKED" else "REPORTED",
                    assignment_ref=ref, report=payload,
                )
            elif kind == "verification_report_delivered":
                task.setdefault("delivery_invocations", []).append(payload.get("invocation"))
                delivered.add(goal_id)
            elif kind == "verification_status_delivered":
                task.setdefault("status_delivery_invocations", []).append(payload.get("invocation"))

    current_reports = {
        row["goal_id"] for row in (projection or {}).get("verification_reports", ())
        if row["applicable"] and row["delivered"]
    }
    for goal_id, operation in reads.values():
        tasks[goal_id].setdefault("uncommitted_reads", []).append(operation)
    for goal_id, task in tasks.items():
        if task.get("report") is not None:
            task["report_applicability"] = (
                "CURRENT" if goal_id in current_reports
                else "HISTORICAL_OR_UNCHECKED"
            )
        if budget is None or (lease := leases.get(goal_id)) is None:
            continue
        if lease in budget.completed:
            if task["state"] == "ISSUED":
                task["state"] = "INTERRUPTED"
            task["budget_settlement"] = "SETTLED"
            task["resource_usage"] = {
                resource.value: amount for resource, amount in budget.completed[lease].items()
            }
        elif lease in budget.reservations:
            task["budget_settlement"] = "RECONCILIATION_REQUIRED"
        elif lease in budget.released:
            task["budget_settlement"] = "RELEASED"
    return list(tasks.values())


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
        evidence = tx.evidence(case_id, include_invalid=True)
        result = case.diagnosis_result if case else None
        active = {row.evidence_id: row.version for row in tx.evidence(case_id)}
        invalid_result_refs: list[JsonValue] = [
            ref for ref, version in result.evidence_versions.items() if active.get(ref) != version
        ] if result else []
        budgets: dict[str, JsonValue] = {}
        verification_budget = None
        for stage in ("INITIALIZATION", "VERIFICATION"):
            try:
                revision, budget = tx.budget(case_id, stage)
            except KeyError:
                continue
            if stage == "VERIFICATION":
                verification_budget = budget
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
        formal_event = next((
            event["payload"] for event in reversed(events)
            if event["kind"] == "diagnosis_turn" and event["payload"].get("diagnostic_decision")
        ), None)
        if result and result.action_identity is not None and (
            formal_event is None
            or result.action_identity != (formal_event.get("invocation"), formal_event.get("tool_call_id"))
            or result.action_digest != formal_event.get("action_digest")
            or DiagnosisDecisionProposal.model_validate(formal_event.get("proposal")) != result.proposal
        ):
            raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
        status = case.status if case else None
        if status is CaseStatus.ABSTAINED and result is None and terminal_event:
            if not terminal_event.get("terminal_action"):
                # Historical executions without an accepted action used ABSTAINED.
                # The underlying Case and journal retain their original values.
                status = CaseStatus.STOPPED
        reason = terminal_event.get("reason") if isinstance(terminal_event, dict) else None
        termination = {
            key: terminal_event[key]
            for key in (
                "trigger", "stop_code", "reason", "secondary_causes", "role", "stage",
                "terminal_response", "terminal_action", "interaction_error", "failure_stage",
                "verification_budget_used", "verification_budget_limits", "presentation_error",
            )
            if key in terminal_event
        } if isinstance(terminal_event, dict) else None
        if formal_event and termination is None:
            termination = {
                "trigger": formal_event.get("closing_trigger") or formal_event["decision"],
                "stop_code": formal_event["decision"], "terminal_response": "accepted",
                "terminal_action": formal_event["decision"], "secondary_causes": [],
            }
        investigation = (terminal_event or {}).get("investigation_snapshot")
        rendered = None
        presentation_error = None
        if case and result:
            try:
                rendered = render_diagnosis_result(result, case.task.output_spec, case.task)
            except Exception as exc:
                presentation_error = f"{type(exc).__name__}: {exc}"
        elif status is not None and isinstance(reason, str):
            rendered = render_diagnosis_stop(status, reason)
        projection = project(tx, case, events) if case is not None and project else None
        from anthill.case.orchestration.report_admission import project_report_audit_events

        projected_events = project_report_audit_events(tx, case_id, events)
        current_fields: dict[str, JsonValue] = {}
        if projection is not None:
            current_fields["current_epistemic"] = projection
            if result is not None:
                current_fields["historical_rendered_answer"] = rendered
                rendered = None
                current_refs = {
                    row["report_ref"] for row in projection["verification_reports"]
                    if (row["eligible_for_rca"] if result.diagnostic_decision == "complete"
                        else row["applicable"] and row["delivered"])
                }
                invalid_result_refs.extend(sorted(set(result.proposal.report_refs) - current_refs))
        return {
            **current_fields,
            "case_id": case_id,
            "case": case.model_dump(mode="json") if case else None,
            "checkpoint_status": (
                "COMPLETE" if case and case.status in {
                    CaseStatus.COMPLETED, CaseStatus.ABSTAINED, CaseStatus.STOPPED, CaseStatus.FAILED,
                } else "INCOMPLETE"
            ),
            "diagnosis_result": result.model_dump(mode="json") if result else None,
            "diagnostic_decision": result.diagnostic_decision if result else None,
            "presentation_error": presentation_error,
            "rendered_answer": rendered,
            "execution_status": status.value if status else None,
            "termination": termination,
            "investigation_snapshot": investigation,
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
            "verification_tasks": recover_verification_tasks(projected_events, verification_budget, projection),
            "observations": [obs.model_dump(mode="json") for obs in tx.observations(case_id)],
            "evidence": [record.model_dump(mode="json") for record in evidence],
            "evidence_invalidations": [
                event.model_dump(mode="json")
                for record in evidence
                for event in tx.invalidations(case_id, record.evidence_id)
            ],
        }
