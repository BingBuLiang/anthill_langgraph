"""Final, request-local presentation of Host-checked knowledge and interactions."""

from json import dumps

from anthill.host.decision_sources import material_delivered
from anthill.host.evidence_access import verified_restore
from anthill.evidence.proposals import OBSERVATION_READ_ACTIONS
from anthill.infrastructure.agent_backends.structured_openai import MAX_INPUT_BYTES
from anthill.evidence.receipts import Receipt
from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_rows, topology_version
from anthill.workbench.cognition import cognition_view
from anthill.workbench.context_pack import build_context_pack
from anthill.workbench.working_set import select_working_set


def project_workbench(context: dict) -> dict:
    """Trim duplicate delivery metadata from all three model views."""
    observations = {row["observation_id"]: row for row in context.get("observation_summary", ())}
    for row in observations.values():
        row.pop("epochs", None)
    if observations:
        context["observation_summary"] = list(observations.values())
    constraints = context.get("task_constraints", {})
    if not {"READ_DEVICE_CONFIG", "READ_CLI"}.intersection(
        constraints.get("allowed_operations", ())
    ):
        constraints.pop("allowed_config_sections", None)
        constraints.pop("denied_config_sections", None)
    if constraints.get("allowed_operations") and (
        transparency := context.get("capability_transparency")
    ):
        transparency.pop("policy_allowed_operations", None)

    return context


def project_archive_windows(tx, case_id, actor, history, output, *, epochs, material):
    authorized = material_delivered(tx, case_id, actor)
    case = tx.get(case_id)
    quoted = {}
    for turn, (_, entries) in enumerate(history, 1):
        for action in entries:
            result = action.get("result")
            if action["name"] not in OBSERVATION_READ_ACTIONS | {"read_cli"} or not isinstance(result, dict) or "text" not in result:
                continue
            pin = result.get("material_ref")
            if not pin or (turn != len(history) and pin not in authorized):
                continue
            span = verified_restore(tx, case_id, result, material)
            if span is None:
                continue
            source = tx.observation(case_id, span.observation_id)
            raw = next(item for item in source.raw_output_refs if item.stream == span.stream)
            observed = tuple(source.payload.get(key) for key in type(epochs).model_fields)
            match = all(value is not None and value == current
                        for value, current in zip(observed, epochs.model_dump().values(), strict=True))
            receipt = Receipt(
                case_id, source.observation_id, span.stream, span.start_byte, span.end_byte,
                span.blob_digest, span.slice_digest, raw, "MATCH" if match else "UNKNOWN",
                observed, case.task.revision,
            )
            window = {
                **receipt.audit(span.receipt_id), "text": result["text"],
                "device": source.device, "operation": source.operation,
                "epoch_match": receipt.epoch_match, "evidence_ref": pin,
                "captured_bytes": raw.captured_bytes, "truncated": raw.truncated,
                "capture_complete": raw.capture_complete,
                "projection_source": "TOOL_RESULT" if turn == len(history) else "REPROJECT",
            }
            quoted[pin] = receipt, window, turn

    def fits(items):
        projected = {**output, "evidence_working_set": items}
        projected["observation_summary"] = _indexed_observations(output["observation_summary"], items)
        return len(dumps(projected, ensure_ascii=False).encode()) <= MAX_INPUT_BYTES

    windows = select_working_set(quoted.values(), fits=fits)
    for item in windows:
        item.pop("receipt_id", None)
        item.pop("source_ref", None)
        if item.get("evidence_ref") not in quoted:
            item.pop("evidence_ref", None)
    return windows


def _indexed_observations(observations, windows):
    """Link observation summaries to projected text only, never to unselected archive ranges."""
    summaries = {row["observation_id"]: dict(row) for row in observations}
    for window in windows:
        summary = summaries.get(window["observation_id"])
        if summary is None or not window.get("text"):
            continue
        span = {key: window[key] for key in ("stream", "start_byte", "end_byte", "evidence_ref")
                if key in window}
        summary.setdefault("working_set_spans", []).append(span)
    return list(summaries.values())


def project_case(tx, case_id, actor, history, snapshot, budget, *, task_hints, capabilities, epochs, store, material, allow_raw):
    case, ledger, topology, selection, observations = snapshot
    pack = build_context_pack(
        case=case, scope=task_hints, network_view=topology, ledger=ledger,
        capabilities=capabilities, budget=budget, budget_stage="VERIFICATION",
        epochs=epochs, observations=observations, relation_projection=selection,
    )
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    structure = selection.citation_basis()
    graph = cognition_view(state, lambda ref, _: topology_version(structure[ref])
                           if ref in structure else (material(tx, case_id, ref) or "").rsplit("@", 1)[-1] or None)
    output = project_workbench(pack.model_dump(mode="json", exclude_none=True))
    output["cognition"] = graph
    refs = set()
    topology_pins = {ref: f"{ref}@{topology_version(basis)}" for ref, basis in structure.items()}
    refs.update(topology_pins[key] for key in topology_rows(output["topology"]) if key in topology_pins)
    for item in output["evidence_summary"]:
        if pin := material(tx, case_id, item["evidence_id"]):
            item["version_ref"] = pin
            refs.add(pin)
    refs.update(row["ref"] for row in graph["relations"])
    for item in graph.get("nodes", ()):
        if "version_ref" in item:
            refs.add(item["version_ref"])
    windows = project_archive_windows(
        tx, case_id, actor, history, output, epochs=epochs, material=material,
    ) if allow_raw and store is not None else []
    if windows:
        output["evidence_working_set"] = windows
        output["observation_summary"] = _indexed_observations(output["observation_summary"], windows)
        refs.update(row["evidence_ref"] for row in windows if "evidence_ref" in row)
    return output, refs
