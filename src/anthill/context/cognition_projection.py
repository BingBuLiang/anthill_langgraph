"""Render only the authorized, public E-C-H projection for the model."""

from collections import defaultdict
from re import fullmatch

from anthill.host.history import VERIFIER

_FIELDS = {"GROUNDS": "sources", "SUPPORTS": "supported_by", "REFUTES": "refuted_by"}
# Leave room for JSON encoders/decoders. Longer paths continue at an exact pin.
_MAX_DEPTH = 48


def _pin(bound):
    ref = bound.get("ref")
    version = bound.get("version")
    return ref if version is None or version == ref else f"{ref}@{version}"


def _order(pin):
    name, _, version = pin.partition("@")
    return int(name[1:]), int(version)


def cognition_tree(context):
    """Read incoming edges in commit order. Node ownership and edge ownership can differ."""
    projection = context["projection"]
    graph = projection["cognition"]
    nodes = {row["version_ref"]: row for row in graph["nodes"]
             if fullmatch(r"[CH][1-9][0-9]*@[1-9][0-9]*", row.get("version_ref", ""))}
    claims = sorted((p for p in nodes if p.startswith("C")), key=_order)
    roots = sorted((p for p in nodes if p.startswith("H")), key=_order)
    verifier = context.get("capability") == VERIFIER
    focus = graph.get("focus")
    reports = defaultdict(list)
    for event in context.get("events", ()):
        message = event.get("message", {})
        if (isinstance(message, dict) and message.get("primitive") == "REPORT"
                and message.get("hypothesis") in nodes):
            reports[message["hypothesis"]].append(message["message_id"])
    candidates = {row["version_ref"]: row for row in projection.get("diagnostic_hypotheses", ())}

    def priority(pin):
        if verifier:
            return pin != focus
        candidate = candidates.get(pin, {})
        if reports[pin]:
            return 0
        if candidate.get("in_current_result"):
            return 1
        return 3 if any(r["applicable"] for r in candidate.get("reports", ())) else 2

    roots.sort(key=priority)
    incoming = defaultdict(list)
    used = set()
    limited = set(graph.get("unavailable_dependencies_of", ()))
    for edge in graph["relations"]:
        target = _pin(edge.get("target", {}))
        bound = edge.get("source", {})
        source = _pin(bound)
        if target not in nodes:
            continue
        # Public topology IDs have no version. Evidence carries its own ID as version.
        versioned = "version" in bound and bound["version"] != source
        if not source or (versioned and source not in nodes):
            limited.add(target)
            continue
        incoming[target].append((source, edge))
        used.add(source)

    expanded = set()
    deferred = []

    def expand(pin, depth=0):
        item = {"ref": pin}
        if pin in expanded:
            return item
        if depth == _MAX_DEPTH:
            deferred.append(pin)
            return item
        expanded.add(pin)
        item.update({k: v for k, v in nodes[pin].items()
                     if k not in {"ref", "version", "version_ref", "communication_id"}})
        if reports[pin]:
            item["incoming_reports"] = reports[pin]
        for source, edge in incoming[pin]:
            child = (expand(source, depth + 1) if source in nodes and source.startswith("C")
                     else {"ref": source})
            child["relation_ref"] = edge["ref"]
            child["relation_producer"] = edge["producer"]
            if edge.get("reason"):
                child["reason"] = edge["reason"]
            item.setdefault(_FIELDS[edge["relation"]], []).append(child)
        return item

    tree = {"hypotheses": [], "other_claims": []}
    if verifier:
        tree["other_hypotheses"] = []
        if focus in roots:
            tree["focus"] = focus
    continuations = []

    def append_root(section, pin):
        tree[section].append(expand(pin))
        for pending in deferred:
            if pending not in expanded:
                continuations.append(expand(pending))
        deferred.clear()

    for pin in roots:
        append_root("other_hypotheses" if verifier and pin != focus else "hypotheses", pin)
    if verifier:
        actor = context["instance_handle"]
        claims.sort(key=lambda p: nodes[p]["producer"]["instance_handle"] != actor)
    # Prefer conclusions over their premises. A second pass covers rootless cycles.
    for pin in claims:
        if pin not in expanded and pin not in used:
            append_root("other_claims", pin)
    for pin in claims:
        if pin not in expanded:
            append_root("other_claims", pin)
    if continuations:
        tree["continuations"] = continuations
    if "evaluations" in graph:
        tree["evaluations"] = graph["evaluations"]
    tree["unavailable_dependencies_of"] = sorted(limited)
    return tree
