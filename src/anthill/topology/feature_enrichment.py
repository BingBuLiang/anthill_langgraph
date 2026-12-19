"""Join confirmed configuration windows to explicit device nodes in the Case transaction."""

import logging

from anthill.evidence.capture import is_configuration_source
from anthill.network.feature_detector import detect_features
from anthill.topology.pool import ValueRecord
from anthill.topology.versions import topology_version


def _notify(tx, case_id, device, added):
    from anthill.host.history import GENERAL
    from anthill.host.instances import ROOT_TASK

    # Match the existing Scoping -> root task and verifier -> assigned task routing.
    for actor, row in tx.instances(case_id).items():
        if row["capability"] != GENERAL or row["status"] == "DONE":
            continue
        scoped = {name: oid for name, (oid, task) in added.items()
                  if row["task_id"] == (task or ROOT_TASK)}
        if not scoped:
            continue
        sources = set(scoped.values())
        seq = tx.record(case_id, kind="feature_discovered", device=device,
                        added_features=sorted(scoped),
                        **({"observation_id": sources.pop()} if len(sources) == 1 else {}))
        tx.enqueue(case_id, actor, seq)


def merge_features(tx, graph, device, detected=None, *, task_id=None):
    """Keep the previous pending snapshot until both storage and notification succeed."""
    case_id = graph.case_id
    pending = tx.pending_features(case_id, device)
    # The later creator of a node need not belong to the task that read the window.
    candidates = pending.copy()
    for name, oid in (detected or {}).items():
        candidates.setdefault(name, [oid, task_id])
    if not candidates:
        return graph
    node = next((n for n in graph.nodes.values() if not n.retracted
                 and n.id.upper() == device and n.type.lower() != "interface"), None)
    if node:
        after = graph
        records = node.properties.get("observed_features", [])
        known = {r.value for r in records if isinstance(r.value, str)}
        added = {name: source for name, source in candidates.items() if name not in known}
        try:
            with tx.savepoint():
                if added:
                    values = records + [
                        ValueRecord(value=name, sources=[added[name][0]], basis="observed")
                        for name in sorted(added)
                    ]
                    props = {**node.properties, "observed_features": values}
                    updated = node.model_copy(update={"properties": props})
                    after = graph.model_copy(update={"nodes": {**graph.nodes, node.id: updated}})
                    tx.replace_topology(graph, after)
                    _notify(tx, case_id, device, added)
                if pending:
                    tx.record(case_id, kind="pending_features", device=device, features={})
            return after
        except Exception:
            logging.exception("Could not merge configuration features for %s", device)
    if candidates != pending:
        tx.record(case_id, kind="pending_features", device=device, features=candidates)
    return graph


def confirmed_features(tx, case_id, actor, origins):
    """Origins bind a confirmed (possibly shortened) window to its exact action."""
    windows = {(turn, index, pin) for turn, index, pin in origins if pin.startswith("window:")}
    if not windows:
        return None
    for _, receipt in tx.actor_events(case_id, actor, kinds=("material_delivered",)):
        windows.difference_update(map(tuple, receipt.get("origins", ())))
    detected = {}
    for turn, index, pin in sorted(windows):
        action = tx.actions(case_id, turn)[index]
        if (action["name"] not in {"read_cli", "read_observation"}
                or action["outcome"] != "EXECUTED"):
            continue
        result = action["result"]
        _, oid, start, end = pin.split(":")
        source = tx.observation(case_id, oid)
        if (source is None or not is_configuration_source(source)
                or result.get("observation_id") != oid or result.get("start_byte") != int(start)
                or result["end_byte"] < int(end)):
            continue
        text = result["text"].encode()[:int(end) - int(start)].decode()
        try:
            names = detect_features(text)
        except Exception:
            logging.exception("Could not detect configuration features for %s", oid)
            continue
        for name in names:
            detected.setdefault(source.device.upper(), {}).setdefault(name, oid)
    if not detected:
        return None
    before = graph = tx.topology(case_id)
    task_id = tx.instances(case_id)[actor]["task_id"]
    for device, features in detected.items():
        graph = merge_features(tx, graph, device, features, task_id=task_id)
    if graph is not before:
        return [topology_version(g.model_dump(mode="json")) for g in (before, graph)]
    return None
