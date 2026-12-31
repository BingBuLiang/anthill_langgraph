"""Order and encode a selected, already authorized topology for model consumption."""

import json
import re
from collections import defaultdict

DISTANCE_RELATIONS = {"physical_link", "attachment_toward"}


def index(rows):
    result = {}
    for row in rows:
        if row["id"] in result:
            raise ValueError("duplicate topology ID")
        result[row["id"]] = row
    return result


def _features(records):
    # Only detector features are known to be additive. Other values may conflict.
    groups = {}
    for record in records:
        metadata = {k: v for k, v in record.items() if k != "value"}
        key = json.dumps(metadata, sort_keys=True)
        group = groups.setdefault(key, {"values": [], **metadata})
        if record["value"] not in group["values"]:
            group["values"].append(record["value"])
    return [{**groups[k], "values": sorted(groups[k]["values"], key=json.dumps)}
            for k in sorted(groups)]


def _member(node):
    item = dict(node, neighbors={})
    props = node.get("properties", {})
    if "observed_features" in props:
        item["properties"] = {**props, "observed_features": _features(props["observed_features"])}
    return item


def _edge_parts(edge):
    details = {k: v for k, v in edge.items()
               if k not in {"id", "source", "relation", "target", "properties"}}
    props = dict(edge.get("properties", {}))
    ports = []
    for names in (("source_port", "local_port", "local"), ("target_port", "remote_port", "remote")):
        # Generic local/remote fields on logical relations need not be interfaces.
        if edge["relation"] not in DISTANCE_RELATIONS:
            names = names[:2]
        keys = [k for k in names if k in props]
        port = None
        if len(keys) == 1:
            prop = props[keys[0]]
            if isinstance(prop.get("value"), str) and prop["value"].strip():
                port = prop["value"]
                # A different property basis must stay attached to the original key.
                if (set(prop) <= {"value", "supports"}
                        and prop.get("supports") == edge.get("supports")):
                    del props[keys[0]]
        ports.append(port)
    if props:
        # Omit only identical provenance. Attribute-specific facts remain explicit.
        details["properties"] = {
            k: {field: value for field, value in prop.items()
                if field != "supports" or value != edge.get("supports")}
            for k, prop in props.items()
        }
    return ports, details


def _layers(adjacent, starts):
    seen = set(starts)
    layer = list(starts)
    while layer:
        yield from layer
        peers = {peer for key in layer for peer in adjacent[key]} - seen
        seen.update(peers)
        layer = sorted(peers)


def _components(nodes, adjacent, source, question, focus, basis):
    def priority(key):
        return (nodes[key]["type"].lower() != "device", -len(adjacent[key]), key)

    roots = sorted(nodes, key=priority)
    focus = sorted(set(focus) & nodes.keys(), key=priority)
    if source in nodes:
        starts, reason = [source], "source"
    elif focus and basis:
        starts, reason = focus, basis
    else:
        mentions = [(match.start(), k) for k in roots if nodes[k]["type"].lower() == "device"
                    and (match := re.search(r"(?<![\w.-])" + re.escape(k) + r"(?![\w-]|\.\w)",
                                            question or "", re.IGNORECASE | re.ASCII))]
        if mentions:
            starts, reason = [min(mentions)[1]], "question_mention"
        elif focus:
            starts, reason = focus[:1], "focus"
        else:
            starts, reason = [], "fallback"

    seen, components = set(), []
    seeds = set(starts)
    for root in [*starts, *roots]:
        if root in seen:
            continue
        order = list(_layers(adjacent, [root]))
        seen.update(order)
        if len(seeds) > 1 and root in seeds:
            local = sorted(seeds.intersection(order), key=priority)
            if len(local) > 1:
                order = list(_layers(adjacent, local))
        components.append({"root": root, "members": order})
    return components, reason


def project_topology(graph, *, source=None, question="", focus=(), basis=None):
    nodes, edges = index(graph["nodes"]), index(graph["edges"])
    adjacent, incident = defaultdict(set), defaultdict(list)
    for eid, edge in edges.items():
        a, b, rel = edge["source"], edge["target"], edge["relation"]
        if a not in nodes or b not in nodes:
            raise ValueError("missing authorized endpoint")
        incident[a].append((rel, b, eid, "both" if a == b else "source"))
        if a != b:
            incident[b].append((rel, a, eid, "target"))
            if rel in DISTANCE_RELATIONS:
                adjacent[a].add(b)
                adjacent[b].add(a)

    components, reason = _components(nodes, adjacent, source, question, focus, basis)
    result = {"scope": graph["scope"], "components": components}
    if not components:
        return result
    result["root_basis"] = reason
    rank = {k: i for i, k in enumerate(k for c in components for k in c["members"])}
    focus = set(focus)
    parts = {eid: _edge_parts(edge) for eid, edge in edges.items()}
    for component in components:
        members = component["members"]
        for pos, key in enumerate(members):
            item = _member(nodes[key])
            for rel, peer, eid, at in sorted(incident[key], key=lambda t: (t[0], rank[t[1]], t[2])):
                entry = {"peer": peer, "edge": eid, "at": at}
                ports, details = parts[eid]
                local, remote = reversed(ports) if at == "target" else ports
                if local:
                    entry["local_port"] = local
                if remote:
                    entry["remote_port"] = remote
                if (key not in focus, rank[key]) <= (peer not in focus, rank[peer]):
                    entry.update(details)
                item["neighbors"].setdefault(rel, []).append(entry)
            members[pos] = item
    return result


def project_query(action, arguments, question):
    """Translate just the returned page, including any ID/type-only endpoints."""
    result = action.get("result", action)
    if not isinstance(result, dict) or not all(isinstance(result.get(k), list)
                                               for k in ("nodes", "edges")):
        return action
    rest = {k: v for k, v in result.items() if k not in {"nodes", "edges"}}
    if any("version" in row for key in ("nodes", "edges") for row in result[key]):
        # Folded receipts have no endpoint facts. Never join them to a later graph.
        rest.update(node_versions=result["nodes"], edge_versions=result["edges"])
    else:
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        node = arguments.get("device", arguments.get("node"))
        rest.update(project_topology(dict(result, scope="query"), question=question,
                                     focus=[node] if node else [], basis="query_target"))
    return rest if result is action else {**action, "result": rest}
