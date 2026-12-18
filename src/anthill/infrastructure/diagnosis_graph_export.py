"""Export existing E–C–H projection from a terminal Runtime checkpoint."""

from fcntl import LOCK_EX, flock
from os import O_RDONLY, close
from os import open as open_fd
from pathlib import Path

from anthill.host.instances import root_task_actor
from anthill.host.history import formal_reports
from anthill.contracts.errors import ContractViolation
from anthill.infrastructure import export_files
from anthill.infrastructure.diagnosis_trace import terminal_sequence
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.export import cognition_view
from anthill.reasoning.graph import load_task_graph
from anthill.topology.versions import topology_version


def load_snapshot(db_path: Path, case_id: str) -> dict:
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        events = tx.diagnosis_events(case_id)
        terminal = terminal_sequence(tx, case, events)
        if terminal is None:
            raise ContractViolation("DIAGNOSIS_TERMINAL_CHECKPOINT_NOT_FOUND")
        actor = root_task_actor(tx, case_id)
        state = load_task_graph(tx, case_id, actor, events=events[:terminal]) if actor else None
        spans = {row.span_id: row for row in tx.spans(case_id, limit=-1)}
        versions = {ref: topology_version(row) for ref, row in tx.topology(case_id).citation_basis().items()}
        graph = cognition_view(state, lambda ref, _: ref if ref in spans else versions.get(ref)) \
            if state else {"nodes": [], "relations": []}
        requested = {node["ref"] for node in graph["nodes"] if node["kind"] == "evidence"}
        locators = {ref: row.model_dump(mode="json") for ref, row in spans.items() if ref in requested}
        rows = tx.instances(case_id)
        verification_reports = [
            msg for msg in formal_reports(tx, case_id)
            if state and rows[msg["receiver"]]["task_id"] == state.task_id
        ]
    result = case.diagnosis_result
    return {
        "case_id": case_id, "terminal_sequence": terminal, "status": case.status.value,
        "cognition_graph": graph, "material_locators": locators,
        "diagnosis_result": result.model_dump(mode="json") if result else None,
        "diagnostic_decision": result.diagnostic_decision if result else None,
        "verification_reports": verification_reports,
        "task_scope": {
            "task_id": state.task_id if state else None,
            "readable_devices": sorted(case.task.readable_devices - case.task.denied_read_devices),
            "excluded_fault_targets": sorted(case.task.excluded_fault_targets),
        },
    }


def export_graphs(db_path: Path, case_id: str, directory: Path) -> dict[str, str]:
    directory.mkdir(parents=True, exist_ok=True)
    path = export_files.export_target(directory, "cognition_graph.json", db_path)
    fd = open_fd(directory, O_RDONLY)
    try:
        flock(fd, LOCK_EX)
        try:
            snapshot = load_snapshot(db_path, case_id)
            export_files.write_atomic(path, export_files.serialize(snapshot))
        except Exception as exc:
            return {"cognition": f"{type(exc).__name__}: {exc}"}
        return {}
    finally:
        close(fd)
