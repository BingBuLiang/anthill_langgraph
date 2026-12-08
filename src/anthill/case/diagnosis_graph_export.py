"""Export the two views from the terminal checkpoint in a Case SQLite archive."""

import json
from fcntl import LOCK_EX, flock
from os import O_RDONLY, close
from os import open as open_fd
from pathlib import Path
from tempfile import NamedTemporaryFile

from anthill.case.diagnosis_graph_svg import render_svg
from anthill.case.diagnosis_visualization import cognition_svg_view
from anthill.case.epistemic_recovery import recover_epistemic_projection
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.errors import ContractViolation
from anthill.network.capabilities import CapabilityRegistry

VIEWS = ("cognition",)
MANIFEST = "diagnosis_graph_exports.json"


def load_snapshot(db_path: Path, case_id: str) -> dict:
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        try:
            case = tx.get(case_id)
        except KeyError as exc:
            raise ContractViolation(f"DIAGNOSIS_CASE_NOT_FOUND: {case_id}") from exc
        events = tx.diagnosis_events(case_id)
        final = next(
            ((sequence, event["payload"]) for sequence, event in reversed(list(enumerate(events, 1)))
             if event["kind"] == "diagnosis_stopped"), None,
        )
        if final is None:
            if not case.diagnosis_result:
                raise ContractViolation("DIAGNOSIS_TERMINAL_CHECKPOINT_NOT_FOUND")
            authority = next((
                index for index, event in reversed(list(enumerate(events, 1)))
                if event["kind"] == "diagnosis_turn"
                and event["payload"].get("action_digest") == case.diagnosis_result.action_digest
                and case.diagnosis_result.action_digest is not None
            ), None)
            if authority is None:
                raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
            projection = recover_epistemic_projection(
                tx, store, case, events, epochs=None, host_policy=None, allow_raw=False,
                freshness_seconds=0, capabilities=CapabilityRegistry(()), parser_versions=frozenset(),
            )
            final = authority, {
                "status": case.status.value, "cognition_graph": projection["cognition_graph"],
                "verification_reports": projection["verification_reports"],
            }
        sequence, terminal = final
        if terminal.get("status") != case.status.value:
            raise ContractViolation("DIAGNOSIS_TERMINAL_STATUS_MISMATCH")
        if not isinstance(graph := terminal.get("cognition_graph"), dict):
            raise ContractViolation("DIAGNOSIS_TERMINAL_GRAPH_NOT_FOUND")
        requested = {node["ref"] for node in graph["nodes"] if node["kind"] == "evidence"}
        locators = {
            row.evidence_id: {
                "observation_id": row.observation_id,
                "config_path": row.source_span.model_dump(mode="json") if row.source_span else None,
            }
            for row in tx.evidence(case_id, include_invalid=True) if row.evidence_id in requested
        }
        locators.update({
            row.span_id: row.model_dump(mode="json")
            for row in tx.spans(case_id, limit=-1) if row.span_id in requested
        })
        locators.update({
            ref: {key: window[key] for key in (
                "observation_id", "stream", "start_byte", "end_byte", "blob_digest", "slice_digest",
            )}
            for event in events[:sequence]
            if event["kind"] == "evidence_window_delivered"
            and (window := event["payload"]).get("substantive") is True
            and (ref := "receipt:" + window["receipt_id"]) in requested
        })
    return {
        "case_id": case_id, "terminal_sequence": sequence, "status": case.status.value,
        "cognition_graph": graph, "material_locators": locators,
        "diagnosis_result": case.diagnosis_result.model_dump(mode="json") if case.diagnosis_result else None,
        "diagnostic_decision": case.diagnosis_result.diagnostic_decision if case.diagnosis_result else None,
        "investigation_snapshot": terminal.get("investigation_snapshot"),
        "verification_reports": terminal["verification_reports"],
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
    write_atomic(manifest, serialize({"case_id": case_id, "status": "WRITING"}))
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
                write_atomic(paths["json"], serialize(snapshot))
                write_atomic(paths["svg"], svg)
                exported[view_type] = {ext: path.name for ext, path in paths.items()}
        except Exception as exc:
            errors[view_type] = f"{type(exc).__name__}: {exc}"
        if view_type in errors:
            for path in paths.values():
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    errors[view_type] += f"; cleanup {path.name}: {exc}"

    write_atomic(
        manifest,
        serialize(
            {
                "case_id": case_id,
                "exports": exported,
                "errors": errors,
            }
        ),
    )
    return errors


def serialize(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def write_atomic(path, contents):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(contents)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
