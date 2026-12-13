"""Final, request-local presentation of Host-checked knowledge and interactions."""

from time import time
from json import dumps
from anthill.host.decision_sources import material_delivered
from anthill.host.evidence_execution import EvidenceAccess
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.agent_backends.structured_openai import MAX_INPUT_BYTES
from anthill.evidence.receipts import Receipt
from anthill.network.selectors import network_view_hints
from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_version
from anthill.workbench.cognition import cognition_view
from anthill.workbench.context_pack import build_context_pack
from anthill.workbench.working_set import projection_basis, select_working_set
from copy import deepcopy
from json import loads
from anthill.host.native_tools import compact_schema

from pydantic_core import to_json

from anthill.topology.versions import project_topology_material


def project_workbench(context: dict) -> dict:
    """Separate projected facts from locators on all three model views."""
    context.pop("evidence_lineage", None)
    observations = {row["observation_id"]: row for row in context.get("observation_summary", ())}
    for row in observations.values():
        row.pop("epochs", None)
    facts = []
    for row in context.get("evidence_summary", ()):
        fact = row.get("fact")
        if fact and fact.get("kind") != "raw_cli":
            facts.append(row)
            continue
        ref = row["observation_id"]
        capture = observations.setdefault(ref, {"observation_id": ref})
        if fact:
            capture.update(evidence_id=row["evidence_id"], active=row.get("active", True),
                           epoch_match=row.get("epoch_match"))
        else:
            capture.setdefault("fact_locators", []).append({
                k: row[k] for k in ("evidence_id", "subject_key", "origin", "active", "epoch_match")
                if k in row
            })
    if "evidence_summary" in context:
        context["evidence_summary"] = facts
    if observations:
        context["observation_summary"] = list(observations.values())
    hypotheses = {
        row["ref"]: row for row in context.get("epistemic_state", {}).get("hypotheses", ())
    }
    for ref, row in hypotheses.items():
        version = row["version"]
        row["version_ref"] = f"{ref}@{version}"
    for node in (context.get("cognition_graph") or {}).get("nodes", ()):
        if node.get("kind") == "hypothesis" and (summary := hypotheses.get(node["ref"])):
            for key in ("mechanism", "rationale"):
                if key in summary and node.get(key) == summary[key]:
                    node.pop(key, None)
    constraints = context.get("task_constraints", {})
    if not {"READ_DEVICE_CONFIG", "READ_CLI"}.intersection(
        constraints.get("allowed_operations", ())
    ):
        constraints.pop("allowed_config_sections", None)
        constraints.pop("denied_config_sections", None)
    feedback = context.get("read_feedback") or {}
    observation = next((row for row in context.get("observation_summary", ())
                        if row.get("observation_id") == feedback.get("observation_id")), None)
    if observation:
        hint = feedback.get("archived_stdout") or {}
        raw = next((row for row in observation.get("raw_output_refs", ())
                    if row.get("stream") == "stdout"), None)
        if raw and hint.get("observation_ids") == [observation["observation_id"]] and all(
            raw.get(key, False) == hint.get(key, False)
            for key in ("captured_bytes", "capture_complete", "truncated")
        ):
            feedback.pop("archived_stdout", None)
    for row in context.get("evidence_summary", ()):
        if row.get("semantic_model_version") is None:
            row.pop("semantic_model_version", None)
    project_topology_material(context.get("topology") or {})
    if (context.get("evidence_access_feedback") or {}).get("operation") == "query_topology":
        project_topology_material(context["evidence_access_feedback"])
    if constraints.get("allowed_operations") and (
        transparency := context.get("capability_transparency")
    ):
        transparency.pop("policy_allowed_operations", None)

    if isinstance(capabilities := context.get("available_capabilities"), list):
        context["available_capabilities"] = [
            {**item, "parameters": compact_schema(item["parameters"], description_limit=200)}
            if isinstance(item, dict) and "parameters" in item else item
            for item in capabilities
        ]
    return context


def suppress_delivered_fact_duplicates(view: dict, *feedbacks: object) -> dict:
    """Prefer explicit, active inspection content when its fact also occurs in the view."""
    inspected = {
        row["evidence_id"]: row["fact"]
        for feedback in feedbacks
        if isinstance(feedback, dict) and feedback.get("active")
        and feedback.get("epoch_match") != "HISTORICAL"
        and isinstance(row := feedback.get("normalized_evidence"), dict) and row.get("fact")
    }
    if not inspected:
        return view
    filtered = [
        row for row in view.get("evidence_summary", ())
        if not (
            row.get("active", True) and row.get("epoch_match") != "MISMATCH"
            and (explicit := inspected.get(row["evidence_id"]))
            and all(explicit.get(key) == value for key, value in row["fact"].items())
        )
    ]
    return {**view, "evidence_summary": filtered}


def _pick(row, *keys):
    return {key: row[key] for key in keys if key in row and row[key] is not None}


def _materials(current, view):
    entries = {}

    def entry(row):
        ref = row["observation_id"]
        item = entries.setdefault(ref, {"ref": ref})
        item.update(_pick(row, "device", "command", "collected_at", "capture_scope"))
        if row.get("operation") != "READ_CLI":
            item.update(_pick(row, "operation"))
        if row.get("status") != "SUCCEEDED":
            item.update(_pick(row, "status", "error", "error_code"))
        if row.get("epoch_match") != "MATCH":
            item.update(_pick(row, "epoch_match"))
        if row.get("active") is False:
            item["active"] = False
        return item

    def stream(item, row):
        name = row.get("stream", "stdout")
        data = item.setdefault("streams", {}).setdefault(name, {})
        data.update(_pick(row, "captured_bytes", "capture_complete", "truncated"))
        return data

    for row in view.pop("observation_summary", ()):
        item = entry(row)
        if row.get("raw_archive_status") != "AVAILABLE":
            item.update(_pick(row, "raw_archive_status", "raw_archive_error"))
        for source in row.get("raw_output_refs", ()):
            if (
                source.get("stream") == "stderr"
                and source.get("captured_bytes") == 0
                and source.get("capture_complete")
                and not source.get("truncated")
            ):
                continue
            stream(item, source)
        item.update(_pick(row, "evidence_id", "fact_locators"))
    for row in current.pop("evidence_working_set", ()):
        data = stream(entry(row), row)
        part = _pick(row, "start_byte", "end_byte", "start_line", "text", "evidence_ref")
        if row.get("text_lossy"):
            part["text_lossy"] = True
        if row.get("source_ref"):
            part["source_ref"] = row["source_ref"]
        data.setdefault("ranges", []).append(part)
    options = view.get("evidence_access_options") or {}
    for row in options.pop("delivered_windows", ()):
        data = stream(entry(row), row)
        if not any(
            r.get("evidence_ref") == row.get("evidence_ref")
            and (r["start_byte"], r["end_byte"]) == (row["start_byte"], row["end_byte"])
            for r in data.get("ranges", ())
        ):
            data.setdefault("previous_ranges", []).append(
                _pick(row, "start_byte", "end_byte", "evidence_ref")
            )
    for item in entries.values():
        streams = item.get("streams", {})
        for data in streams.values():
            ranges = data.get("ranges")
            if not ranges:
                data["availability"] = "EMPTY" if data.get("captured_bytes") == 0 else "RETRIEVABLE"
                continue
            ranges.sort(key=lambda part: part["start_byte"])
            end = 0
            complete = data.get("capture_complete") and not data.get("truncated")
            for part in ranges:
                complete = complete and end == part["start_byte"] and not part.get("text_lossy")
                end = part["end_byte"]
            data["coverage"] = (
                "FULL" if complete and end == data.get("captured_bytes") else "PARTIAL"
            )
        if set(streams) == {"stdout"}:
            item.update(item.pop("streams")["stdout"])
    if entries:
        view["materials"] = list(entries.values())


_PRIVATE = {
    "blob_digest",
    "slice_digest",
    "digest",
    "content_sha256",
    "receipt_id",
    "receipt_refs",
    "projected_receipt_refs",
    "next_delivery",
    "not_yet_confirmed_ranges",
    "new_confirmed_coverage_bytes",
    "previously_delivered_ranges",
    "max_window_bytes",
    "task_revision",
    "projection_source",
    "pending_delivery",
    "unconfirmed_ranges",
}


def _present(value, seen):
    if isinstance(value, list):
        return [_present(row, seen) for row in value]
    if not isinstance(value, dict):
        return value
    if {"request_id", "case_id", "operation", "device"} <= value.keys():
        value = {k: v for k, v in value.items() if k not in {"request_id", "case_id", "task_ref"}}
    if value.get("report_ref") and value.get("indexed"):
        locator = _pick(
            value, "report_ref", "target_ref", "target_version", "coverage", "status", "applicable"
        )
        locator["availability"] = "RETRIEVABLE"
        if value.get("delivery_status") == "UNCONFIRMED":
            locator["citation"] = "RECALL_REQUIRED"
        return locator
    if value.get("report_ref") and "rationale" in value:
        key = ("REPORT", value["report_ref"], value.get("target_version"))
        if key in seen:
            return _pick(
                value,
                "report_ref",
                "target_version",
                "status",
                "execution_outcome",
                "stop_reason",
                "applicable",
            )
        seen.add(key)
    if (
        value.get("primitive") in ("HANDOFF", "REPORT")
        and "payload" in value
        and value.get("message_id")
    ):
        key = (value["primitive"], value["message_id"])
        if key in seen:
            return _pick(value, "primitive", "message_id")
        seen.add(key)
        value = _pick(value, "primitive", "message_id", "correlation_ref", "payload")
    if value.get("relation_type") == "ROUTE_NEXT_HOP":
        value = value.copy()
        target = value.get("reported_target") or value.get("target_object") or {}
        if "prefix" in target and "observer" in target:
            value.pop("reported_target" if value.get("reported_target") else "target_object")
            for key, item in target.items():
                field = {
                    "observer": "source",
                    "prefix": "destination_prefix",
                    "interface": "egress",
                    "out_interface": "egress",
                }.get(key, key)
                if field in value:
                    value.setdefault("route", {})[field] = item
                else:
                    value[field] = item
    return {
        key: item
        if key in {"fact", "attributes", "arguments", "parameters"}
        else _present(item, seen)
        for key, item in value.items()
        if key not in _PRIVATE
    }


def project_request(messages: list[dict], current: dict) -> list[dict]:
    """Prefer current knowledge over repeated feedback, then the latest real exchange."""
    projected = list(messages)
    current = deepcopy(current)
    view = current.get("context_pack", current.get("context", {}))
    _materials(current, view)
    if view.get("initial_handoff") and view.get("scoping_result"):
        view["scoping_result"] = _pick(
            view["scoping_result"],
            "outcome",
            "stop_reason",
            "return_trigger",
            "limitations",
            "scoping_raw_coverage",
            "topology_refs",
            "observation_refs",
            "evidence_refs",
        )
    if current.get("exact_targets"):
        targets = current["exact_targets"]
        devices = (view.get("investigation_scope") or {}).get("observation_targets", ())
        if all(set(row) == {"device"} for row in targets) and {
            row["device"] for row in targets
        } == set(devices):
            view["investigation_scope"].pop("observation_targets", None)
    seen = set()
    # Process the Workbench first even when feedback precedes it in JSON order.
    for key in ("context_pack", "context"):
        if key in current:
            current = {key: current.pop(key), **current}
            break
    projected[-1] = {**messages[-1], "content": to_json(_present(current, seen)).decode()}
    for index in reversed(range(len(messages) - 1)):
        message = messages[index]
        if message.get("role") == "tool":
            result = loads(message["content"])
            public = _present(result, seen)
            if result != public:
                projected[index] = {**message, "content": to_json(public).decode()}
    return projected



def project_archive_windows(tx, case_id, actor, history, budget, output, *, store, epochs, material):
    if store is None:
        return []
    authorized = material_delivered(tx, case_id, actor)
    case = tx.get(case_id)
    row = tx.instances(case_id)[actor]
    access = EvidenceAccess(
        store=store, case=lambda: case, actor=actor, allow_text=True, budget=budget,
        trace=DiagnosisTrace(case_id, store), epochs=epochs,
        remaining_seconds=lambda: row["deadline"] - time(),
        persist_budget=lambda _: None,
        raw_turn_bytes=(row.get("limits") or {}).get("model_raw_bytes"),
    )
    quoted = {}
    for turn, (_, entries) in enumerate(history, 1):
        for action in entries:
            result = action.get("result")
            if action["name"] != "restore_evidence" or not isinstance(result, dict):
                continue
            pin = result.get("material_ref")
            if not pin or (turn != len(history) and pin not in authorized):
                continue
            if material(tx, case_id, pin) != pin:
                continue
            span = tx.span(case_id, pin)
            source = tx.observation(case_id, span.observation_id)
            raw = next(item for item in source.raw_output_refs if item.stream == span.stream)
            receipt = Receipt(
                case_id, source.observation_id, span.stream, span.start_byte, span.end_byte,
                span.blob_digest, span.slice_digest, raw, access.epoch_match(source),
                access.epoch_snapshot(source)[1], case.task.revision,
            )
            # The tool has already reserved/settled transmission and verified this range.
            # This temporary projection cache cannot be used as independent delivery authority.
            access.receipts[span.receipt_id] = receipt
            access.working_set.access_recency[receipt.locator] = turn
            if pin in authorized:
                access.working_set.recent_exploration[receipt.locator] = turn
            window = {
                **receipt.audit(span.receipt_id), "text": result["text"],
                "device": source.device, "operation": source.operation,
                "epoch_match": receipt.epoch_match, "evidence_ref": pin,
                "captured_bytes": raw.captured_bytes, "truncated": raw.truncated,
                "capture_complete": raw.capture_complete,
                "projection_source": "TOOL_RESULT" if turn == len(history) else "REPROJECT",
            }
            quoted[pin] = {"operation": "restore", "status": "OK", "windows": [window]}
    if not quoted:
        return []
    access.working_set.sequence = len(history)
    decision_refs, associated_refs = projection_basis(output)
    windows = select_working_set(
        access, list(quoted.values()), decision_refs=decision_refs,
        associated_refs=associated_refs, current_stdout_only=True,
        fits=lambda items: len(dumps([output, items], ensure_ascii=False).encode()) <= MAX_INPUT_BYTES,
    )
    for item in windows:
        item.pop("receipt_id", None)
        item.pop("source_ref", None)
        if item.get("evidence_ref") not in quoted:
            item.pop("evidence_ref", None)
    return windows

def project_case(tx, case_id, actor, history, snapshot, budget, *, capabilities, epochs, store, material, allow_raw):
    case, ledger, topology, selection, observations = snapshot
    pack = build_context_pack(
        case=case, scope=tx.scope(case_id), network_view=topology, ledger=ledger,
        capabilities=capabilities, budget=budget, budget_stage="VERIFICATION",
        epochs=epochs, observations=observations, relation_projection=selection,
    )
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    structure = selection.citation_basis()
    graph = cognition_view(state, lambda ref, _: topology_version(structure[ref])
                           if ref in structure else (material(tx, case_id, ref) or "").rsplit("@", 1)[-1] or None)
    output = project_workbench(pack.model_dump(mode="json", exclude_none=True))
    if supported_views := network_view_hints(observations, epochs):
        output.setdefault("authorized_investigation", {})["network_view_capabilities"] = supported_views
    output["cognition"] = graph
    refs = set()
    topology_pins = {ref: f"{ref}@{topology_version(basis)}" for ref, basis in structure.items()}
    for row in (*output["topology"]["nodes"], *output["topology"]["edges"]):
        if pin := topology_pins.get(row["id"]):
            row["version_ref"] = pin
            refs.add(pin)
    for item in output["evidence_summary"]:
        if item.get("fact") and (pin := material(tx, case_id, item["evidence_id"])):
            item["version_ref"] = pin
            refs.add(pin)
    refs.update(row["ref"] for row in graph["relations"])
    for item in graph.get("nodes", ()):
        if "version_ref" in item:
            refs.add(item["version_ref"])
    windows = project_archive_windows(tx, case_id, actor, history, budget, output, store=store, epochs=epochs, material=material) if allow_raw else []
    if windows:
        output["evidence_working_set"] = windows
        refs.update(row["evidence_ref"] for row in windows if "evidence_ref" in row)
    return output, refs
