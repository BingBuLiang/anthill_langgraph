"""Export existing E–C–H projection from a terminal Runtime checkpoint."""

from fcntl import LOCK_EX, flock
from os import O_RDONLY, close
from os import open as open_fd
from pathlib import Path

from anthill.communication.messages import formal_reports
from anthill.contracts.errors import ContractViolation
from anthill.infrastructure import export_files
from anthill.infrastructure.diagnosis_graph_svg import cognition_svg_view, render_svg
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_ref

VIEWS = ("cognition",)
MANIFEST = "diagnosis_graph_exports.json"


def cognition_view(state: EpistemicState, material) -> dict:
    """Serialize the complete terminal graph, including original citation receipt IDs."""
    hypotheses = state.hypothesis_refs
    claims = state.claims
    relations = state.current_relations(lambda ref: material(ref, "source_ref"))
    evidence = {
        r.source.ref
        for r in relations
        if r.source.ref not in state.claims and not topology_ref(r.source.ref)
    }
    nodes = [{"kind": "evidence", "ref": ref} for ref in sorted(evidence)]
    for ref in (*sorted(claims), *hypotheses):
        row = state.claims.get(ref) or state.hypothesis(ref)
        assert row is not None
        explanation = state.explanation(ref, row.version) if ref in hypotheses else None
        nodes.append(
            {
                **({"rationale": explanation} if explanation else {}),
                "kind": "claim" if ref in state.claims else "hypothesis",
                **row.model_dump(mode="json"),
                "version_ref": f"{ref}@{row.version}",
            }
        )
    return {
        "nodes": nodes,
        "relations": [dict(ref=row.ref, **row.model_dump(mode="json")) for row in relations],
    }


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
        spans = {row.span_id: row for row in tx.spans(case_id, limit=-1)}
        graph = cognition_view(state, lambda ref, _: ref if ref in spans else None)
        requested = {node["ref"] for node in graph["nodes"] if node["kind"] == "evidence"}
        locators = {ref: row.model_dump(mode="json") for ref, row in spans.items() if ref in requested}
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
