"""Join confirmed configuration windows to explicit device nodes in the Case transaction."""

import logging

from anthill.evidence.capture import is_configuration_source
from anthill.network.feature_detector import detect_features
from anthill.topology.pool import ValueRecord
from anthill.topology.versions import topology_version


def merge_features(tx, graph, device, detected=None, *, task_id=None, sources=None):
    """Keep the previous pending snapshot until both storage and notification succeed."""
    from anthill.host.features import publish_features, sync_staged_features

    case_id = graph.case_id
    pending, hits = tx.pending_feature_snapshot(case_id, device)
    # The later creator of a node need not belong to the task that read the window.
    candidates = pending.copy()
    for name, oid in (detected or {}).items():
        candidates.setdefault(name, [oid, task_id])
    if not candidates and detected is None:
        return graph
    node = next((n for n in graph.nodes.values() if not n.retracted
                 and n.id.upper() == device and n.type.lower() != "interface"), None)
    if node:
        after = graph
        records = node.properties.get("observed_features", [])
        if not records and not candidates:
            return graph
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
                publish_features(tx, after, device, added)
                if pending:
                    tx.record(case_id, kind="pending_features", device=device, features={})
            return after
        except Exception:
            logging.exception("Could not merge configuration features for %s", device)
            if not candidates:
                # A no-hit window still checks for missing rows of previously known hints.
                candidates = {r.value: [r.sources[0], task_id] for r in records if r.sources}
    changed = candidates != pending
    for name, incoming in (sources or {}).items():
        previous = hits.setdefault(name, [])
        for hit in incoming:
            if hit not in previous:
                previous.append(hit)
                changed = True
    if changed:
        tx.record(case_id, kind="pending_features", device=device, features=candidates,
                  **({"sources": hits} if hits else {}))
    if not node and candidates:
        try:
            with tx.savepoint():
                sync_staged_features(tx, case_id, device, candidates)
        except Exception:
            # Keep the committed discovery for restart, even if ledger writes failed.
            logging.exception("Could not synchronize staged features for %s", device)
    return graph


def _window(tx, case_id, actor, origin, retry):
    turn, index, pin = origin
    action = tx.actions(case_id, turn)[index]
    if (action["actor"] != actor or action["ordinal"] != index
            or action["name"] not in {"read_cli", "read_observation"}
            or action["outcome"] != "EXECUTED"):
        return None
    result = action["result"]
    _, oid, start, end = pin.split(":")
    start, end = int(start), int(end)
    source = tx.observation(case_id, oid)
    if (source is None or not is_configuration_source(source)
            or result.get("observation_id") != oid or result.get("start_byte") != start
            or not start < end <= result["end_byte"]):
        return None
    text = result["text"].encode()[:end - start].decode()
    if retry:
        from anthill.evidence.sources import verified_restore

        # Verify exactly the delivered prefix against the authorized archive, not the unsent tail.
        window = dict(result, material_ref=pin, end_byte=end, text=text)
        if verified_restore(tx, case_id, window, material=None) is None:
            raise ValueError("Configuration window no longer available")
    return source.device.upper(), oid, text


def confirmed_features(tx, case_id, actor, origins, *, retry=False):
    """Process a batch of fresh or explicitly pending origins independently."""
    detected, failed, sources = {}, set(), {}
    task_id = tx.instances(case_id)[actor]["task_id"]
    for origin in sorted(origins):
        try:
            window = _window(tx, case_id, actor, origin, retry)
            if window is None:
                if retry:
                    failed.add(origin)
                continue
            device, oid, text = window
            names = detect_features(text)
            features = detected.setdefault(device, {})
            for name in names:
                features.setdefault(name, oid)
                sources.setdefault(device, {}).setdefault(name, []).append(
                    {"task_id": task_id, "actor": actor, "origin": list(origin)}
                )
        except Exception:
            logging.exception("Could not detect configuration features for %s", origin)
            failed.add(origin)
    transition = None
    if detected:
        before = graph = tx.topology(case_id)
        for device, features in detected.items():
            graph = merge_features(tx, graph, device, features, task_id=task_id,
                                   sources=sources.get(device))
        if graph is not before:
            transition = [topology_version(g.model_dump(mode="json")) for g in (before, graph)]
    return transition, failed
