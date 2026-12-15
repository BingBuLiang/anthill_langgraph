"""Apply only acknowledged writes, checking topology transition hashes."""

import hashlib
from collections import defaultdict

from anthill.topology.pool import TopologyPool
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
    compile_correct_topology,
    compile_record_topology,
)
from anthill.topology.versions import entity_ref, topology_version


def transition(pool, event, result, delivered, spans):
    before, after = result["_topology_transition"]
    if topology_version(pool.model_dump(mode="json")) != before:
        raise ValueError("missing prior topology")
    model, compile_items = (
        (RecordTopology, compile_record_topology)
        if event["raw"]["name"] == "record_topology"
        else (CorrectTopology, compile_correct_topology)
    )
    proposal = model.model_validate(event["tool"]["args"])
    sources = []
    for ref in proposal.sources:
        if ref.startswith("obs:"):
            (ref,) = [s for s in delivered if s in spans and spans[s].observation_id == ref]
        sources.append(ref.partition("@")[0])
    graph = pool.model_copy(deep=True)
    for item, outcome in zip(
        compile_items(proposal, sources=list(dict.fromkeys(sources))),
        result["_operations"],
        strict=True,
    ):
        if outcome["ok"] and outcome.get("changed"):
            if item.path != outcome["path"] or not graph.apply(item.operation)["ok"]:
                raise ValueError("unmatched topology operation")
    if topology_version(graph.model_dump(mode="json")) != after:
        raise ValueError("topology hash mismatch")
    return graph


def project(case_id, events, observations, evidence, spans, notes):
    state = {}
    graph = TopologyPool(case_id=case_id)
    delivered = defaultdict(set)

    def put(group, key, value):
        if state.get(key) != value:
            op = "edit" if key in state else "add"
            if value.get("retracted"):
                op = "remove"
            state[key] = value
            event["changes"].append(dict(group=group, key=key, value=value, op=op))

    def window(ref):
        span = spans.get(ref)
        if not span or span.observation_id not in state:
            return
        text = state[span.observation_id]["streams"].get(span.stream)
        if text is None:
            return
        data = text.encode()[span.start_byte : span.end_byte]
        if hashlib.sha256(data).hexdigest() != span.slice_digest:
            notes.append(f"{ref} 切片摘要不匹配")
            return
        put(
            "span",
            ref,
            dict(
                observation_id=span.observation_id,
                stream=span.stream,
                start=span.start_byte,
                end=span.end_byte,
                text=data.decode(),
            ),
        )

    for event in events:
        raw = event["raw"]
        result = raw.get("result")
        actor = event["agent"]
        if "read" in event:
            oid = result["observation_id"]
            if oid in observations:
                obs = observations[oid]
                event["read"] = [
                    obs["device"],
                    obs["payload"].get("executed_command") or event["read"][1],
                ]
                if not result.get("reused"):
                    put("obs", oid, obs)
                    for row in evidence[oid]:
                        put("ev", row["evidence_id"], row)
        if raw["kind"] == "material_delivered":
            delivered[actor].update(raw.get("raw_spans", []))
            for ref in raw.get("raw_spans", []):
                window(ref)
        if raw["kind"] == "action" and isinstance(result, dict):
            window(result.get("material_ref"))
            if "_topology_transition" in result:
                try:
                    graph = transition(graph, event, result, delivered[actor], spans)
                except (KeyError, ValueError, TypeError) as exc:
                    notes.append(
                        f"#{event['step']} 拓扑版本无法核对，未投影该批次 ({type(exc).__name__})"
                    )
                    continue
                for group, objects in (("node", graph.nodes), ("edge", graph.edges)):
                    for key, obj in objects.items():
                        put(group, entity_ref(group, key), obj.model_dump(mode="json"))
        if raw["kind"] == "cognition_committed" and raw.get("changed", True):
            p = raw["payload"]
            for name, group in (("hypotheses", "hyp"), ("claims", "claim")):
                for row in p[name]:
                    put(group, row["ref"], dict(row, rationale=p["explanations"].get(row["ref"])))
            for rel in p["relations"]:
                put(
                    "rel",
                    str((rel["source"], rel["relation"], rel["target"], rel["producer"])),
                    rel,
                )
    if missing := observations.keys() - state.keys():
        notes.append(f"{len(missing)} 条观测未能定位创建步骤，未投影。")
