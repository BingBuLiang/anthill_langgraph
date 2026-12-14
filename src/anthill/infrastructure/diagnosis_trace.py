"""Append-only trace for one diagnosis execution, including attempted model calls."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from subprocess import DEVNULL, SubprocessError, check_output

from pydantic import JsonValue

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.entrypoints.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.evidence.material_names import CaseReferences
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore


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



class DiagnosisTrace:
    """Provider and initialization audit; SQLite assigns committed case sequence numbers."""

    def __init__(self, case_id: str, store: SQLiteDomainStore | None) -> None:
        self.case_id = case_id
        self.store = store
        self.material_refs = CaseReferences(case_id, store)
        self.events: list[dict[str, JsonValue]] = []

    def record(self, kind: str, model: StrictModel) -> None:
        self.append(kind, model.model_dump(mode="json"))

    def append(self, kind: str, payload: dict[str, JsonValue]) -> None:
        event = {"kind": kind, "recorded_at": datetime.now(UTC).isoformat(), "payload": payload}
        if self.store is None:
            self.events.append(event)
        else:
            with self.store.transaction() as tx:
                tx.record(self.case_id, **event)


def diagnosis_snapshot(tx: DomainTransaction, case_id: str) -> dict:
    """Inspect one committed snapshot. Never resume or re-admit a result while exporting."""
    case = tx.get(case_id)
    events = tx.diagnosis_events(case_id)
    terminal = next((e for e in reversed(events) if e["kind"] in {"finished", "stopped"}), None)
    evidence = tx.evidence(case_id, include_invalid=True)
    result = case.diagnosis_result
    if result is not None and (
        terminal is None or terminal["kind"] != "finished"
        or terminal["outcome"] != case.status.value
        or result.action_identity != (terminal["turn"], terminal["tool_call_id"])
        or result.action_digest != terminal["action_digest"]
    ):
        raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
    active = {record.evidence_id: record.version for record in tx.evidence(case_id)}
    invalid = sorted(
        ref for ref, version in result.evidence_versions.items() if active.get(ref) != version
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
    observations = tx.observations(case_id)
    ids = tuple(dict.fromkeys(e["message_id"] for e in events if "message_id" in e
                             and e["kind"] in {"sent", "closed"}))
    messages = [tx.message(case_id, identity) for identity in ids]
    invoked = {e["turn"]: e["actor"] for e in events if e["kind"] == "invoked"}
    deliveries = [
        {"turn": e["turn"], "recipient": invoked[e["turn"]], "confirmed": e["confirmed"]}
        for e in events if e["kind"] == "delivery"
    ]
    return {
        "case_id": case_id, "case": case.model_dump(mode="json"),
        "execution_status": case.status.value,
        "checkpoint_status": "COMPLETE" if terminal and not tx.relations(case_id) else "INCOMPLETE",
        "diagnosis_result": result.model_dump(mode="json") if result else None,
        "diagnostic_decision": result.diagnostic_decision if result else None,
        "termination": terminal,
        "investigation_snapshot": {
            "observation_refs": [record.observation_id for record in observations],
            "evidence_refs": sorted(active),
            **({"saved_results": [{
                "result_ref": row["ref"], "kind": row["proposal"]["kind"],
                "status": "SAVED_NOT_ADMITTED",
                "summary": row["proposal"].get("summary") or row["proposal"].get("reason"),
            } for row in events if row["kind"] == "result_proposed"]}
              if any(row["kind"] == "result_proposed" for row in events) else {}),
        } if terminal and not result else None,
        "result_applicability": (
            "INVALIDATED" if invalid else "HISTORICAL_NETWORK_STATE_UNCHECKED"
        ) if result else None,
        "invalid_result_refs": invalid,
        "budgets": budgets, "events": list(events), "messages": messages,
        "deliveries": deliveries,
        "open_requests": tx.relations(case_id),
        "observations": [record.model_dump(mode="json") for record in observations],
        "evidence": [record.model_dump(mode="json") for record in evidence],
        "evidence_invalidations": [
            event.model_dump(mode="json")
            for record in evidence for event in tx.invalidations(case_id, record.evidence_id)
        ],
    }


def recover_diagnosis_trace(store: SQLiteDomainStore, case_id: str) -> dict:
    with store.transaction(write=False) as tx:
        try:
            snapshot = diagnosis_snapshot(tx, case_id)
        except KeyError as exc:
            raise ContractViolation("DIAGNOSIS_CHECKPOINT_NOT_FOUND") from exc
        case = tx.get(case_id)
    result = case.diagnosis_result
    termination = snapshot["termination"]
    if result:
        snapshot["rendered_answer"] = render_diagnosis_result(result, case.task.output_spec)
    elif termination:
        snapshot["rendered_answer"] = render_diagnosis_stop(case.status, termination["reason_code"])
    else:
        snapshot["rendered_answer"] = None
    return snapshot
