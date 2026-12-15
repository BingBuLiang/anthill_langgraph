"""Emit immutable object versions at the first documented write boundary."""

import hashlib
from copy import deepcopy

from .events import normalize
from .parser import parse


def topology(p, obs, catalog, state):
    added = set(p["topology_nodes_added"] + p["new_topology_refs"])
    changed = p["topology_attributes_changed"]
    for key, row in catalog.items():
        sources = [s for s in row["sources"] if set(s["refs"]) <= set(p["evidence_refs"])]
        if key not in added and key not in changed and not sources:
            continue
        if key in added:
            state[key] = dict(row, sources=[], attributes={}, attribute_sources={})
        obj = state[key]
        obj["sources"].extend(s for s in sources if s not in obj["sources"])
        for field in changed.get(key, []):
            # A later configuration read can replace the origin of a priority.
            owner = row if "object" in row else catalog[row["source"]]
            matches = [
                item
                for item in obs["payload"]["vrp_cli_topology"]
                if item["object"] == owner["object"]
                and field in item["attributes"]
                and (
                    "target" not in row
                    or item["interface"] == catalog[row["target"]]["object"]["identity"]["name"]
                )
            ]
            (item,) = matches
            obj["attributes"][field] = item["attributes"][field]
            obj["attribute_sources"][field] = sources
        yield ("node" if "object" in row else "edge"), key, deepcopy(obj)


def build(root):
    result, tables, question = parse(root)
    events = list(normalize(root, result["diagnosis_trace"]))
    observations = {a["observation_id"]: a for a in tables["observations"]}
    evidence = {a["evidence_id"]: a for a in tables["evidence"]}
    catalog = {a["id"]: a for a in tables["topology_nodes"] + tables["topology_edges"]}
    topo, current = {}, {}

    def put(group, key, value):
        old = current.get(key)
        if old != value:
            current[key] = value
            e["changes"].append(
                dict(group=group, key=key, value=value, op="edit" if old else "add")
            )

    for e in events:
        p = e["raw"]["payload"]
        if "read" in e and p.get("observation_id") and not p.get("reused"):
            oid = p["observation_id"]
            obs = observations[oid]
            put("obs", oid, obs)
            for ref in p["evidence_refs"]:
                if ref in evidence and evidence[ref]["observation_id"] == oid:
                    put("ev", ref, evidence[ref])
            for group, key, value in topology(p, obs, catalog, topo):
                put(group, key, value)
        if e["kind"] == "evidence_window_delivered":
            data = current[p["observation_id"]]["streams"][p["stream"]].encode()
            part = data[p["start_byte"] : p["end_byte"]]
            if hashlib.sha256(part).hexdigest() != p["slice_digest"]:
                raise ValueError("Evidence slice mismatch")
            put(
                "span",
                p["evidence_ref"],
                dict(
                    observation_id=p["observation_id"],
                    stream=p["stream"],
                    start=p["start_byte"],
                    end=p["end_byte"],
                    text=part.decode(),
                ),
            )
        if e["kind"] == "cognition_committed":
            for h in p["hypotheses"]:
                put(
                    "hyp",
                    h["ref"],
                    dict(h, basis=p["hypothesis_evaluation_basis"].get(h["ref"], [])),
                )
            for c in p["claims"]:
                put("claim", c["ref"], c)
            for a in p["evaluations"]:
                put("eval", str((a["subject"], a["producer"])), a)
            for rel in p["relations"]:
                put(
                    "rel",
                    str((rel["source"], rel["relation"], rel["target"], rel["producer"])),
                    rel,
                )
        if e["kind"] == "diagnosis_stopped":
            e["final"] = result["diagnosis_result"]
            e["answer"] = result["rendered_answer"]
    if set(topo) != set(catalog) or not (observations.keys() | evidence.keys()) <= current.keys():
        raise ValueError("Unaccounted pool records")
    for key, obj in topo.items():
        for field in ("attributes", "attribute_sources"):
            if obj[field] != catalog[key][field]:
                raise ValueError(f"Topology mismatch {key} {field}")
        if sorted(obj["sources"], key=str) != sorted(catalog[key]["sources"], key=str):
            raise ValueError(f"Topology sources mismatch {key}")
    return dict(name=root.name, question=question, events=events)
