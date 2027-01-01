"""Apply only acknowledged writes, checking topology transition hashes."""

import hashlib
from collections import defaultdict

from pydantic import ValidationError

from anthill.network.feature_detector import detect_features
from anthill.reasoning.records import Relation
from anthill.topology.pool import (
    Edge,
    Node,
    RetractNode,
    ReviseProperty,
    TargetUnavailable,
    TopologyPool,
    UpsertNode,
    ValueRecord,
)
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
    compile_correct_topology,
    compile_record_topology,
)
from anthill.topology.versions import entity_ref, topology_version


def action_parts(raw):
    feedback = raw.get("feedback")
    result = feedback if isinstance(feedback, dict) else raw.get("result")
    return result, raw.get("runtime_facts") or {}


def _archives(events):
    """Collect authoritative entity snapshots emitted on topology archive."""
    rows = []
    for index, event in enumerate(events):
        raw = event["raw"]
        if raw.get("kind") != "topology_archived":
            continue
        entities = []
        for pin, row in (raw.get("entities") or {}).items():
            if not isinstance(row, dict):
                continue
            try:
                if row.get("relation") is not None:
                    entities.append(("edge", Edge.model_validate(row)))
                else:
                    entities.append(("node", Node.model_validate(row)))
            except ValidationError:
                continue
        if entities:
            rows.append((index, entities))
    return rows


def _fit(graph, target, archives, start):
    """Find one later archive snapshot whose entity updates reproduce target."""
    for index, entities in archives:
        if index <= start:
            continue
        candidate = graph.model_copy(deep=True)
        changed = []
        for kind, entity in entities:
            table = candidate.nodes if kind == "node" else candidate.edges
            current = table.get(entity.id)
            if current is None or current == entity:
                continue
            table[entity.id] = entity
            changed.append((kind, entity.id))
        if changed and topology_version(candidate.model_dump(mode="json")) == target:
            return candidate
    return None


def _detect_features(raw, observations):
    """Reconstruct the complete configuration lines confirmed by this delivery."""
    detected = {}
    for item in sorted(raw.get("origins") or ()):
        if not isinstance(item, list) or len(item) < 3:
            continue
        pin = item[2]
        if not isinstance(pin, str) or not pin.startswith("window:"):
            continue
        parts = pin.split(":")
        if len(parts) != 4:
            continue
        _, oid, left, right = parts
        try:
            left, right = int(left), int(right)
        except ValueError:
            continue
        obs = observations.get(oid)
        if not obs or obs.get("origin") != "EXPLICIT_CONFIG":
            continue
        text = (obs.get("streams") or {}).get("stdout")
        if text is None:
            continue
        data = text.encode("utf-8")
        if not 0 <= left < right <= len(data):
            continue
        captured = len(data)
        for output in obs.get("outputs") or ():
            if output.get("stream") == "stdout":
                captured = output.get("captured_bytes", captured)
                break
        complete = data[left:right]
        line_start = left == 0 or data[left - 1 : left] == b"\n"
        if not line_start:
            _, separator, complete = complete.partition(b"\n")
            if not separator:
                complete = b""
        if right < captured and complete and not complete.endswith(b"\n"):
            complete = complete.rpartition(b"\n")[0]
        try:
            chunk = complete.decode("utf-8")
        except UnicodeDecodeError:
            continue
        device = obs.get("device", "").upper()
        for name in detect_features(chunk):
            detected.setdefault(device, {}).setdefault(name, oid)
    return detected


def _merge_features(graph, detected):
    merged = graph.model_copy(deep=True)
    for device, features in detected.items():
        node = next(
            (
                row
                for row in merged.nodes.values()
                if not row.retracted
                and row.id.upper() == device
                and row.type.lower() != "interface"
            ),
            None,
        )
        if node is None:
            continue
        records = node.properties.get("observed_features", [])
        known = {record.value for record in records if isinstance(record.value, str)}
        added = {name: oid for name, oid in features.items() if name not in known}
        if not added:
            continue
        values = records + [
            ValueRecord(value=name, sources=[oid], basis="observed")
            for name, oid in sorted(added.items())
        ]
        properties = {**node.properties, "observed_features": values}
        merged.nodes[node.id] = node.model_copy(update={"properties": properties})
    return merged


def _bind_refs(refs, delivered, spans):
    bound = []
    for ref in refs:
        if ref == "task:question":
            bound.append(ref)
            continue
        if ref.startswith("O"):
            matches = [s for s in delivered if s in spans and spans[s].observation_id == ref]
            ref = matches[0] if matches else ref
        bound.append(ref.partition("@")[0])
    return list(dict.fromkeys(bound))


def transition(pool, event, result, delivered, spans, facts=None):
    facts = facts or {}
    transitions = facts.get("topology_transition") or (result or {}).get("_topology_transition")
    if not transitions:
        raise ValueError("missing topology transition")
    before, after = transitions
    if topology_version(pool.model_dump(mode="json")) != before:
        raise ValueError("missing prior topology")
    name = event["raw"]["name"]
    model, compile_items = (
        (RecordTopology, compile_record_topology)
        if name == "record_topology"
        else (CorrectTopology, compile_correct_topology)
    )
    proposal = model.model_validate(event["tool"]["args"])
    if isinstance(proposal, RecordTopology):
        items = compile_items(
            proposal, sources=_bind_refs(proposal.sources, delivered, spans)
        )
    else:
        items = [
            item._replace(
                operation=(
                    item.operation.model_copy(
                        update={"sources": _bind_refs(item.operation.sources, delivered, spans)}
                    )
                    if item.operation is not None and hasattr(item.operation, "sources")
                    else item.operation
                )
            )
            for item in compile_items(proposal)
        ]
    graph = pool.model_copy(deep=True)
    outcomes = (result or {}).get("_operations") if isinstance(result, dict) else None
    pairs = (
        zip(items, outcomes)
        if isinstance(outcomes, list) and len(outcomes) == len(items)
        else ((item, None) for item in items)
    )
    for item, outcome in pairs:
        operation = item.operation
        if operation is None:
            continue
        if outcome is not None and (
            item.path != outcome.get("path") or not outcome.get("ok") or not outcome.get("changed")
        ):
            continue
        if (
            isinstance(operation, UpsertNode) and "observed_features" in operation.properties
        ) or (
            isinstance(operation, (ReviseProperty, RetractNode))
            and operation.property == "observed_features"
        ):
            continue
        try:
            applied = graph.apply(operation)
        except TargetUnavailable:
            continue
        if not applied.get("ok"):
            continue
        if outcome is None and not applied.get("changed"):
            continue
        if outcome is not None and applied.get("changed") != outcome.get("changed"):
            raise ValueError("unmatched topology operation")
    if topology_version(graph.model_dump(mode="json")) != after:
        raise ValueError("topology hash mismatch")
    return graph


def _line_slice(text, first, last):
    data = text.encode("utf-8")
    lines = []
    start = 0
    size = len(data)
    while start < size:
        newline = data.find(b"\n", start)
        if newline == -1:
            lines.append((start, size))
            break
        lines.append((start, newline + 1))
        start = newline + 1
    if first < 1 or last < first or last > len(lines):
        return None
    begin, end = lines[first - 1][0], lines[last - 1][1]
    return data[begin:end].decode("utf-8"), begin, end


def project(case_id, events, observations, spans, notes):
    state = {}
    graph = TopologyPool(case_id=case_id)
    delivered = defaultdict(set)

    def put(group, key, value):
        task = event["raw"]["task_id"] if group in {"hyp", "claim", "rel"} else None
        identity = (task, key) if task else key
        if state.get(identity) != value:
            op = "edit" if identity in state else "add"
            if value.get("retracted"):
                op = "remove"
            state[identity] = value
            change = dict(group=group, key=key, value=value, op=op)
            if task:
                change["task_id"] = task
            event["changes"].append(change)

    def window(ref):
        if not isinstance(ref, str):
            return
        span = spans.get(ref)
        if not span or ref in state:
            return
        obs = state.get(span.observation_id)
        if not obs:
            notes.append(f"{ref} 找不到来源观测")
            return
        if hasattr(span, "start_line"):
            value = span.model_dump(mode="json")
            value["line_range"] = [span.start_line, span.end_line]
            value["device"] = obs.get("device")
            value["command"] = obs.get("command")
            streams = obs.get("streams") or {}
            text = streams.get(span.stream)
            if text is None:
                notes.append(f"{ref} 缺少 {span.stream} 流原文")
            else:
                sliced = _line_slice(text, span.start_line, span.end_line)
                if sliced is None:
                    notes.append(f"{ref} 行范围超出归档原文")
                else:
                    value["text"], value["start"], value["end"] = sliced
            put("span", ref, value)
            return
        # Legacy byte-span projection.
        value = span.model_dump(mode="json")
        value["start"] = value.pop("start_byte")
        value["end"] = value.pop("end_byte")
        text = obs["streams"].get(span.stream)
        if text is not None:
            data = text.encode()[span.start_byte : span.end_byte]
            if (
                any(r["stream"] == span.stream and r["digest"] == span.blob_digest
                    for r in obs["raw_output_refs"])
                and len(data) == span.end_byte - span.start_byte
                and hashlib.sha256(data).hexdigest() == span.slice_digest
            ):
                value["text"] = data.decode()
            else:
                notes.append(f"{ref} 归档或切片校验失败")
        put("span", ref, value)

    def sync_entities():
        for group, objects in (("node", graph.nodes), ("edge", graph.edges)):
            for key, obj in objects.items():
                put(group, entity_ref(group, key), obj.model_dump(mode="json"))

    files = {
        (obs["snapshot_id"], obs["workspace_path"]): oid
        for oid, obs in observations.items() if obs.get("workspace_path")
    }
    archives = _archives(events)
    for index, event in enumerate(events):
        raw = event["raw"]
        result, facts = action_parts(raw)
        actor = event["agent"]
        name = raw.get("name")
        oid = event.get("observation_id") or (
            result.get("observation_id") if isinstance(result, dict) else None
        ) or facts.get("observation_id")
        if raw["kind"] == "topology_capture" and raw.get("observation_id") in observations:
            captured = raw["observation_id"]
            put("obs", captured, observations[captured])
        if raw["kind"] == "action" and name == "bash" and isinstance(result, dict):
            event["files"] = {}
            for path in facts.get("accessed") or ():
                source = files.get((result.get("snapshot_id"), path))
                event["files"][path] = source
                if source:
                    put("obs", source, observations[source])
        if raw["kind"] == "action" and oid in observations:
            obs = observations[oid]
            if name == "read_cli":
                put("obs", oid, obs)
            if name in {"read_cli", "read_observation", "read_evidence", "record_evidence"}:
                previous = event.get("read") or [None, None]
                command = (
                    obs.get("command")
                    or (obs.get("payload") or {}).get("executed_command")
                    or previous[1]
                )
                event["read"] = [obs.get("device"), command]
            if name in {"read_observation", "read_evidence"}:
                event["observation_id"] = oid
        if raw["kind"] == "material_delivered":
            delivered[actor].update(raw.get("raw_spans", []))
            feature = raw.get("feature_transition")
            if feature:
                before, after = feature
                if topology_version(graph.model_dump(mode="json")) != before:
                    fitted = _fit(graph, before, archives, index)
                    if fitted is not None:
                        graph = fitted
                if topology_version(graph.model_dump(mode="json")) != after:
                    candidate = _merge_features(graph, _detect_features(raw, observations))
                    if topology_version(candidate.model_dump(mode="json")) == after:
                        graph = candidate
                    else:
                        fitted = _fit(candidate, after, archives, index) or _fit(
                            graph, after, archives, index
                        )
                        if fitted is not None:
                            graph = fitted
                        else:
                            notes.append(
                                f"#{event['step']} 拓扑特征更新无法核对，未投影该批次"
                            )
                sync_entities()
        if raw["kind"] == "action" and isinstance(result, dict):
            if name == "record_evidence" and raw["outcome"] == "EXECUTED":
                for entry in result.get("evidence_refs") or ():
                    window(entry.get("ref") if isinstance(entry, dict) else entry)
            if name in {"read_cli", "read_observation"} and raw["outcome"] == "EXECUTED":
                window(result.get("material_ref"))
            if facts.get("topology_transition") or "_topology_transition" in result:
                transition_pair = facts.get("topology_transition") or result["_topology_transition"]
                before, after = transition_pair
                if topology_version(graph.model_dump(mode="json")) != before:
                    fitted = _fit(graph, before, archives, index)
                    if fitted is not None:
                        graph = fitted
                try:
                    graph = transition(graph, event, result, delivered[actor], spans, facts)
                except (KeyError, ValueError, TypeError) as exc:
                    fitted = _fit(graph, after, archives, index)
                    if fitted is not None:
                        graph = fitted
                    else:
                        notes.append(
                            f"#{event['step']} 拓扑版本无法核对，未投影该批次 ({type(exc).__name__})"
                        )
                sync_entities()
        if raw["kind"] == "cognition_committed" and raw.get("changed", True):
            p = raw["payload"]
            for name, group in (("hypotheses", "hyp"), ("claims", "claim")):
                for row in p[name]:
                    put(group, row["ref"], dict(row, rationale=p["explanations"].get(row["ref"])))
            for rel in p["relations"]:
                put("rel", Relation.model_validate(rel).ref, rel)
        if raw["kind"] == "relation_retracted":
            key = raw["relation_ref"]
            put("rel", key, {**state[raw["task_id"], key], "retracted": True})
    if missing := observations.keys() - state.keys():
        notes.append(f"{len(missing)} 条观测未能定位创建步骤，未投影。")
    if missing := spans.keys() - state.keys():
        notes.append(f"{len(missing)} 条证据片段未能定位注册步骤，未投影。")
