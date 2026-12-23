"""Read-only investigation progress, independent of material delivery."""

from collections import Counter
from copy import copy

from anthill.topology.versions import topology_id

_CLOSED = {"INVESTIGATED", "IRRELEVANT"}


def investigation_view(entries, *, delivered, assigned, request, graph, evidence):
    """SQLite orders device rows before their features. Never infer scope from a note."""
    current = {node["version_ref"] for node in graph["nodes"]}
    current.update(row["version_ref"] for row in evidence)
    related, devices = set(), set()
    if request:
        entries = [row for row in entries if row["scope"] == "DEVICE"]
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
        devices.update(row["device"] for row in evidence if row["version_ref"] in related)
        devices.update(row["device"] for row in entries if related.intersection(row["refs"]))

    groups, tasks = {}, []
    for row in entries:
        device, feature = row["device"], row["feature"]
        if request and (device not in devices or feature and not related.intersection(row["refs"])):
            continue
        entry = {"status": row["status"]}
        if not request:
            entry["item_id"] = row["item_id"]
        if row["scope"] == "TASK":
            entry["feature"] = feature
            tasks.append(entry)
        elif feature is None:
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
    if request:
        return groups
    return {"TASK": tasks, "DEVICE": groups}


def _compact_items(items, level, group, key):
    kept = []
    omitted, details = Counter(), Counter()
    for entry in items:
        status = entry["status"]
        if "note" in entry:
            details["notes"] += 1
        count = (len(entry.get("refs", ())) + len(entry.get("unavailable_refs", ()))
                 + entry.get("withheld_refs", 0))
        if count:
            details["refs"] += count
        # At the final reduction retain the original order and a usable prefix of
        # large open groups. The device parent and delegated summaries stay visible.
        if level == 2 and "feature" in entry and (
            status in _CLOSED or ("item_id" in entry and len(kept) >= 24)
        ):
            omitted[status] += 1
            continue
        summary = {k: entry[k] for k in ("item_id", "feature", "status") if k in entry}
        if entry.get("unavailable_refs"):
            summary["unavailable_refs_count"] = len(entry["unavailable_refs"])
        kept.append(summary)
    if omitted:
        group[f"omitted_{key}"] = dict(omitted)
    if details:
        group["omitted_details"] = dict(details)
    return kept


def compact_ledger(view: dict, level: int) -> dict:
    """Reproduce a single request's measured omissions without changing the checkpoint."""
    if not level:
        return view
    ledger = view["diagnostic_ledger"]
    owner = isinstance(ledger.get("TASK"), list)
    groups = {}
    devices = ledger["DEVICE"] if owner else ledger
    open_count = 0
    for device, row in devices.items():
        group = groups[device] = {}
        items = [row, *row.get("features", ())]
        parent, *features = _compact_items(items, level, group, "features")
        open_count += sum(entry["status"] not in _CLOSED for entry in items)
        group.update(parent)
        if features:
            group["features"] = features
    if owner:
        groups = {"DEVICE": groups}
        groups["TASK"] = _compact_items(ledger["TASK"], level, groups, "tasks")
        groups["open_count"] = open_count + sum(
            entry["status"] not in _CLOSED for entry in ledger["TASK"]
        )
    source = view["source_revision"]
    manifest = dict(source["presentation"], ledger_level=level)
    revision = copy(source)
    revision["presentation"] = manifest
    return dict(view, diagnostic_ledger=groups, source_revision=revision)
