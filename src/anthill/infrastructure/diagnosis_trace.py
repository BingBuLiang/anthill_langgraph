"""Append-only trace for one diagnosis execution, including attempted model calls."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from subprocess import DEVNULL, SubprocessError, check_output

from pydantic import JsonValue

from anthill.case.records import CaseStatus
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import matches_binding
from anthill.infrastructure.storage.sqlite_store import (
    DomainTransaction,
    SQLiteDomainStore,
)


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
                ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
                cwd=root, timeout=2, stderr=DEVNULL,
            ))
    except (OSError, SubprocessError):
        pass
    digests = {}
    for name, directory, extensions in (
        ("package", package, {".py", ".md", ".yaml", ".yml", ".mjs", ".json"}),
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


def trace_event(kind, payload):
    return {"kind": kind, "recorded_at": datetime.now(UTC).isoformat(), "payload": payload}


class DiagnosisTrace:
    """Provider and initialization audit; SQLite assigns committed case sequence numbers."""

    def __init__(self, case_id: str, store: SQLiteDomainStore | None) -> None:
        self.case_id = case_id
        self.store = store
        self.events: list[dict[str, JsonValue]] = []

    def record(self, kind: str, model: StrictModel) -> None:
        self.append(kind, model.model_dump(mode="json"))

    def append(self, kind: str, payload: dict[str, JsonValue]) -> None:
        event = trace_event(kind, payload)
        if self.store is None:
            self.events.append(event)
        else:
            with self.store.transaction() as tx:
                tx.record(self.case_id, **event)


def terminal_sequence(tx, case, events) -> int | None:
    """Locate the committed end of the trace and verify its native FINISH binding."""
    sequence = next((i for i in range(len(events), 0, -1)
                     if events[i - 1]["kind"] in {"finished", "stopped"}), None)
    terminal = events[sequence - 1] if sequence else None
    result = case.diagnosis_result
    if terminal and terminal["kind"] == "stopped" and (result or "result_digest" in terminal):
        if (case.status != CaseStatus.STOPPED or result is None or result.decision != "PARTIAL"
                or terminal.get("finalized_by") != "HOST"
                or tx.stop_digest(terminal["actor"], terminal["reason_code"], result) != terminal.get("result_digest")):
            raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
        return sequence
    if result is not None and (
        terminal is None or terminal["kind"] != "finished"
        or terminal["outcome"] != case.status.value
        or tx.finish_digest(result, (terminal["turn"], terminal["tool_call_id"])) != terminal["action_digest"]
    ):
        raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
    if terminal and result is None and (
        terminal["kind"] == "finished" or case.status not in {CaseStatus.STOPPED, CaseStatus.FAILED}
    ):
        raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
    return sequence


def terminal_ledger(tx: DomainTransaction, case_id: str) -> dict | None:
    """Read the final task rows and verified terminal action in one offline snapshot."""
    case = tx.get(case_id)
    events = tx.diagnosis_events(case_id)
    sequence = terminal_sequence(tx, case, events)
    if sequence is None:
        return None
    terminal = events[sequence - 1]
    result = case.diagnosis_result
    return {
        "case_id": case_id, "status": case.status.value,
        "reason": terminal.get("reason_code", terminal["outcome"]),
        "results": [item.result_id for item in result.results] if result else [],
        "tasks": {task: tx.ledger_entries(case_id, task) for task in sorted(tx.tasks(case_id))},
    }


def diagnosis_snapshot(tx: DomainTransaction, case_id: str) -> dict:
    """Inspect one committed snapshot. Never resume or re-admit a result while exporting."""
    case = tx.get(case_id)
    events = tx.diagnosis_events(case_id)
    sequence = terminal_sequence(tx, case, events)
    terminal = events[sequence - 1] if sequence else None
    evidence = tx.spans(case_id, limit=-1)
    result = case.diagnosis_result
    observations = tx.observations(case_id)
    observations_by_id = {row.observation_id: row for row in observations}
    active = {span.span_id: span for span in evidence}
    invalid = sorted(
        ref for ref, source in result.source_bindings.items()
        if not matches_binding(case_id, ref, source,
                               observations_by_id.get(source.span.observation_id), active.get(ref))
    ) if result else []
    budgets = {}
    try:
        revision, budget = tx.budget(case_id)
    except KeyError:
        pass
    else:
        phase = "execution" if tx.execution(case_id)[0] else "INITIALIZATION"
        budgets[phase] = {
            "revision": revision,
            "limits": {key.value: value for key, value in budget.limits.items()},
            "used": {key.value: value for key, value in budget.used.items()},
            "pending_reservations": {
                reservation: {key.value: value for key, value in quota.items()}
                for reservation, quota in budget.reservations.items()
            },
        }
    open_requests = tx.relations(case_id)
    ids = tuple(dict.fromkeys(e["message_id"] for e in events if "message_id" in e
                             and e["kind"] in {"sent", "closed"}))
    messages = [tx.message(case_id, identity) for identity in ids]
    invoked = {e["turn"]: e["actor"] for e in events if e["kind"] == "invoked"}
    deliveries = [
        {"turn": e["turn"], "recipient": invoked[e["turn"]], "confirmed": e["confirmed"]}
        for e in events if e["kind"] == "delivery"
    ]
    investigation = None
    if terminal and not result:
        investigation = {
            "observation_refs": [record.observation_id for record in observations],
            "evidence_refs": sorted(active),
        }
        saved = [{
            "result_ref": row["ref"], "kind": row["proposal"]["kind"],
            "status": "SAVED_NOT_ADMITTED",
            "summary": row["proposal"].get("summary") or row["proposal"].get("reason"),
        } for row in events if row["kind"] == "result_proposed"]
        if saved:
            investigation["saved_results"] = saved
    case_data = case.model_dump(mode="json")
    return {
        "case_id": case_id, "case": case_data,
        "execution_status": case.status.value,
        "checkpoint_status": "COMPLETE" if terminal and not open_requests else "INCOMPLETE",
        "diagnosis_result": case_data["diagnosis_result"],
        "diagnostic_decision": result.diagnostic_decision if result else None,
        "termination": terminal,
        "investigation_snapshot": investigation,
        "result_applicability": (
            "INVALIDATED" if invalid else "HISTORICAL_NETWORK_STATE_UNCHECKED"
        ) if result else None,
        "invalid_result_refs": invalid,
        "budgets": budgets, "events": list(events), "messages": messages,
        "deliveries": deliveries,
        "open_requests": open_requests,
        "observations": [record.model_dump(mode="json") for record in observations],
        "evidence": [record.model_dump(mode="json") for record in evidence],
    }
