"""Export the two views from the terminal checkpoint in a Case SQLite archive."""

import json
from collections import defaultdict
from datetime import datetime
from fcntl import LOCK_EX, flock
from hashlib import sha256
from os import O_RDONLY, close
from os import open as open_fd
from pathlib import Path
from tempfile import NamedTemporaryFile

from anthill.case.diagnosis_graph_svg import render_svg
from anthill.case.diagnosis_visualization import DiagnosisGraphSnapshot
from anthill.case.orchestration.explanation_graph import project_causal_links
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.explanation import ExplanationEdgeKind, ExplanationGraphSummary

VIEWS = ("diagnostic_reasoning", "fault_causal")
MANIFEST = "diagnosis_graph_exports.json"


def load_snapshot(db_path: Path, case_id: str) -> DiagnosisGraphSnapshot:
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        try:
            case = tx.get(case_id)
        except KeyError as exc:
            raise ContractViolation(f"DIAGNOSIS_CASE_NOT_FOUND: {case_id}") from exc
        events = tx.diagnosis_events(case_id)
        final = next(
            (
                (index, event)
                for index, event in reversed(list(enumerate(events, 1)))
                if event.get("kind") in {"diagnosis_stopped", "diagnosis_failed"}
            ),
            None,
        )
        if final is None:
            raise ContractViolation("DIAGNOSIS_TERMINAL_CHECKPOINT_NOT_FOUND")
        sequence, event = final
        terminal = event["payload"]
        if not isinstance(terminal, dict) or terminal.get("status") != case.status.value:
            raise ContractViolation("DIAGNOSIS_TERMINAL_STATUS_MISMATCH")
        if not isinstance(graph_data := terminal.get("explanation_graph"), dict):
            raise ContractViolation("DIAGNOSIS_TERMINAL_GRAPH_NOT_FOUND")
        graph = ExplanationGraphSummary.model_validate(graph_data)
        if not any(row.kind is ExplanationEdgeKind.CAUSES for row in graph.edges):
            symptoms, links = project_causal_links(graph.nodes, case.task.goal.symptoms)
            if links:
                graph = graph.model_copy(update={
                    "nodes": (*graph.nodes, *symptoms), "edges": (*graph.edges, *links),
                })
        observations = tx.observations(case_id)
        evidence = tx.evidence(case_id, include_invalid=True)
        invalidations = defaultdict(list)
        if isinstance(recorded_at := event.get("recorded_at"), str):
            as_of = datetime.fromisoformat(recorded_at)
            for item in tx.case_invalidations(case_id):
                if item.recorded_at <= as_of:
                    invalidations[item.evidence_id].append(item.model_dump(mode="json"))
        findings = tx.findings(case_id)
        # Committed revisions retain the unabridged label even when the graph label is short.
        interpretations = {
            identity: item.payload
            for item in graph.nodes
            if item.kind == "candidate_interpretation_revision"
            and item.payload.get("applicability") == "CURRENT"
            and isinstance(identity := item.payload.get("ref"), str)
        }
        partial = terminal.get("partial_diagnosis")
        if isinstance(partial, dict) and isinstance(
            rows := partial.get("candidate_interpretations"), list
        ):
            for row in rows:
                if isinstance(row, dict) and isinstance(identity := row.get("ref"), str):
                    interpretations[identity] = row

    def preview(kind, material, observation):
        observation_id = observation.get("observation_id")
        if not observation_id or observation.get("raw_archive_status") != "AVAILABLE":
            return None
        try:
            if kind == "evidence_span":
                stream = material["stream"]
                window = store.read_raw_output(
                    case,
                    observation_id,
                    stream,
                    byte_range=(material["start_byte"], material["end_byte"]),
                )
                if sha256(window.data).hexdigest() != material["slice_digest"]:
                    return None
                return window.text
            if path := material.get("source_span"):
                return store.read_raw_output(
                    case,
                    observation_id,
                    "stdout",
                    line=path["raw_line_start"],
                    after=min(3, path["raw_line_end"] - path["raw_line_start"]),
                ).text
        except DomainError:
            # The immutable source references remain useful when a local archive is unavailable.
            return None
        return None

    return DiagnosisGraphSnapshot(
        graph=graph,
        case=case.model_dump(mode="json"),
        terminal=terminal,
        terminal_sequence=sequence,
        result=case.diagnosis_result,
        observations={
            row.observation_id: row.model_dump(mode="json", exclude={"payload"})
            for row in observations
        },
        evidence={row.evidence_id: row.model_dump(mode="json") for row in evidence},
        invalidations=dict(invalidations),
        findings={row.finding_id: row.model_dump(mode="json") for row in findings},
        interpretations=interpretations,
        preview=preview,
    )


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
                view = snapshot.view(view_type)
                svg = render_svg(view)
                write_atomic(paths["json"], serialize(view))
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
