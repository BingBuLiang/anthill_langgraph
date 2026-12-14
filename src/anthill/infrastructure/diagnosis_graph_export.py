"""Export existing E–C–H projection from a terminal Runtime checkpoint."""

from fcntl import LOCK_EX, flock
from os import O_RDONLY, close
from os import open as open_fd
from pathlib import Path

from anthill.contracts.errors import ContractViolation
from anthill.evidence.references import evidence_pin
from anthill.infrastructure import export_files
from anthill.infrastructure.diagnosis_graph_svg import render_svg
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import EpistemicState
from anthill.host.report_authority import formal_reports
from anthill.workbench.cognition import cognition_view
from anthill.workbench.diagnosis_visualization import cognition_svg_view

VIEWS = ("cognition",)
MANIFEST = "diagnosis_graph_exports.json"


def load_snapshot(db_path: Path, case_id: str) -> dict:
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        events = tx.diagnosis_events(case_id)
        terminal = next((index for index, event in reversed(tuple(enumerate(events, 1)))
                         if event["kind"] in {"finished", "stopped"}), None)
        if terminal is None:
            raise ContractViolation("DIAGNOSIS_TERMINAL_CHECKPOINT_NOT_FOUND")
        state = EpistemicState.from_events(case_id, events[:terminal])
        records = {row.evidence_id: row for row in tx.evidence(case_id)}
        graph = cognition_view(
            state, lambda ref, _: evidence_pin(records[ref]) if ref in records else (
                ref if ref.startswith("span:") and tx.span(case_id,ref) else None),
            bounded=False,
        )
        requested = {node["ref"] for node in graph["nodes"] if node["kind"] == "evidence"}
        locators = {
            ref: {
                "observation_id": record.observation_id,
                "config_path": (record.source_span.model_dump(mode="json")
                                if record.source_span else None),
            }
            for ref, record in records.items() if ref in requested
        }
        locators.update({
            row.span_id: row.model_dump(mode="json")
            for row in tx.spans(case_id, limit=-1) if row.span_id in requested
        })
        verification_reports = list(formal_reports(tx, case_id))
    result = case.diagnosis_result
    return {
        "case_id": case_id, "terminal_sequence": terminal, "status": case.status.value,
        "cognition_graph": graph, "material_locators": locators,
        "diagnosis_result": result.model_dump(mode="json") if result else None,
        "diagnostic_decision": result.diagnostic_decision if result else None,
        "verification_reports": list(verification_reports),
        "task_scope": {
            "readable_devices": sorted(case.task.readable_devices - case.task.denied_read_devices),
            "excluded_fault_targets": sorted(case.task.excluded_fault_targets),
        },
    }


def export_graphs(db_path: Path, case_id: str, directory: Path) -> dict[str, str]:
    directory.mkdir(parents=True, exist_ok=True)
    # Serialize writers sharing an artifact directory without introducing a lock file.
    fd = open_fd(directory, O_RDONLY)
    try:
        flock(fd, LOCK_EX)
        return _export_graphs(db_path, case_id, directory)
    finally:
        close(fd)


def _export_graphs(db_path: Path, case_id: str, directory: Path) -> dict[str, str]:
    manifest = directory / MANIFEST
    export_files.write_atomic(
        manifest, export_files.serialize({"case_id": case_id, "status": "WRITING"}),
    )
    snapshot = None
    load_error = ""
    errors = {}
    exported = {}
    try:
        snapshot = load_snapshot(db_path, case_id)
    except Exception as exc:
        load_error = f"{type(exc).__name__}: {exc}"

    for view_type in VIEWS:
        paths = {ext: directory / f"{view_type}_graph.{ext}" for ext in ("svg", "json")}
        try:
            if snapshot is None:
                errors[view_type] = load_error
            else:
                svg = render_svg(cognition_svg_view(snapshot))
                export_files.write_atomic(paths["json"], export_files.serialize(snapshot))
                export_files.write_atomic(paths["svg"], svg)
                exported[view_type] = {ext: path.name for ext, path in paths.items()}
        except Exception as exc:
            errors[view_type] = f"{type(exc).__name__}: {exc}"
        if view_type in errors:
            for path in paths.values():
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    errors[view_type] += f"; cleanup {path.name}: {exc}"

    export_files.write_atomic(
        manifest,
        export_files.serialize(
            {
                "case_id": case_id,
                "exports": exported,
                "errors": errors,
            }
        ),
    )
    return errors
