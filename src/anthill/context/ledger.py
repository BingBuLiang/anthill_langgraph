"""Read-only investigation progress, independent of material delivery."""

from collections import Counter
from copy import copy

from anthill.topology.versions import topology_id

_CLOSED = {"INVESTIGATED", "IRRELEVANT"}


def investigation_view(entries, *, delivered, assigned, request, graph, evidence):
    """SQLite orders device rows before their features. Never infer scope from a note."""
    current = {node["version_ref"] for node in graph["nodes"]}
    current.update(row["evidence_id"] for row in evidence)
    related, devices = set(), set()
    if request:
        target_pin = request["hypothesis"]
        related.add(target_pin)
        devices.update(assigned[target_pin].fault_targets)
        devices.update(topology_id(pin) for pin in request.get("targets", ()))
        # Follow only already projected sources of the exact assignment. Historical
        # links with an unavailable source cannot reintroduce it through the ledger.
        sources = {}
        for edge in graph["relations"]:
            target, source = edge["target"], edge["source"]
            pin = source["ref"]
            if pin.startswith("claim:"):
                pin = f"{pin}@{source['version']}"
            if pin in current:
                sources.setdefault(f"{target['ref']}@{target['version']}", set()).add(pin)
        pending = [target_pin]
        while pending:
            unseen = sources.get(pending.pop(), set()) - related
            pending.extend(unseen)
            related.update(unseen)
        related.update(current.intersection(request.get("references", ())))
        devices.update(row["device"] for row in evidence if row["evidence_id"] in related)
        devices.update(row["device"] for row in entries if related.intersection(row["refs"]))

    groups = {}
    for row in entries:
        device, feature = row["device"], row["feature"]
        if request and (device not in devices or feature and not related.intersection(row["refs"])):
            continue
        entry = {"status": row["status"]}
        if "item_id" in row:
            entry["item_id"] = row["item_id"]
        if not request:
            entry.update({k: row[k] for k in ("scope", "context", "question", "observation_refs")
                          if k in row})
        if feature is None:
            groups[device] = entry
        else:
            entry["feature"] = feature
            groups[device].setdefault("features", []).append(entry)
        if request:
            continue
        if row["note"]:
            entry["note"] = row["note"]
        for pin in row["refs"]:
            if pin not in delivered:
                entry["withheld_refs"] = entry.get("withheld_refs", 0) + 1
            else:
                key = "refs" if pin in current else "unavailable_refs"
                entry.setdefault(key, []).append(pin)
    for device_row in groups.values():
        if features := device_row.get("features"):
            features.sort(key=lambda f: f["status"] in _CLOSED)
    return [{"device": device, **row} for device, row in groups.items()]


def compact_ledger(view: dict, level: int) -> dict:
    """Reproduce a single request's measured omissions without changing the checkpoint."""
    if not level:
        return view
    groups = []
    for row in view["diagnostic_ledger"]:
        group = {k: row[k] for k in ("item_id", "device", "status") if k in row}
        omitted = Counter()
        for feature in row.get("features", ()):
            status = feature["status"]
            if level == 2 and status in _CLOSED:
                omitted[status] += 1
            else:
                group.setdefault("features", []).append(
                    {k: feature[k] for k in ("item_id", "feature", "question", "scope", "status") if k in feature}
                )
        if omitted:
            group["omitted_features"] = dict(omitted)
        details = Counter()
        for entry in (row, *row.get("features", ())):
            if "note" in entry:
                details["notes"] += 1
            count = len(entry.get("refs", ())) + len(entry.get("unavailable_refs", ()))
            if count or entry.get("withheld_refs"):
                details["refs"] += count + entry.get("withheld_refs", 0)
        if details:
            group["omitted_details"] = dict(details)
        groups.append(group)
    source = view["source_revision"]
    manifest = dict(source["presentation"], ledger_level=level)
    revision = copy(source)
    revision["presentation"] = manifest
    return dict(view, diagnostic_ledger=groups, source_revision=revision)
