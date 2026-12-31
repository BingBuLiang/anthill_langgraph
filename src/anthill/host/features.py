"""Synchronize delivered configuration windows and verified static captures separately."""

import logging

from anthill.case.ledger import ensure_visible_features, staged_features, visible_features
from anthill.host.time_budget import now as time
from anthill.host import history
from anthill.host.instances import ROOT_TASK
from anthill.host.policy import owns_diagnostic_task
from anthill.topology.feature_enrichment import merge_features
from anthill.topology.query import authorized_feature_source, source_lookup


def sync_static_features(tx, case, task_id, outputs):
    """Use only the enrolled, epoch-checked selection. Never publish a physical
    property or a delivery receipt on behalf of a background reader.
    """
    from anthill.network.feature_detector import detect_features
    from anthill.topology.expansion.inputs import CONFIGS

    case_id = case.case_id
    configs = [o for o in outputs if o.command in CONFIGS]
    if not configs:
        return
    # Immutable observations survive restart. Re-check selection and permissions
    # before reusing even an empty scan. Never replay stale events on their own.
    scans = {e["observation_id"]: e["features"] for e in tx.diagnosis_events(case_id)
             if e["kind"] == "static_features_scanned"}
    expected = set()
    for output in configs:
        oid = output.observation_id
        source = tx.observation(case_id, oid)
        if not authorized_feature_source(case, source, output.device):
            continue
        if oid not in scans:
            scans[oid] = sorted(detect_features(output.text))
            tx.record(case_id, kind="static_features_scanned", observation_id=oid,
                      device=output.device, features=scans[oid])
        expected.update((output.device, name) for name in scans[oid])
    tx.ensure_ledger_features(case_id, task_id, expected)


def sync_staged_features(tx, case_id, device, pending):
    """A missing topology node delays publication, not investigation of an enrolled device."""
    features = list(staged_features(tx, tx.get(case_id), device, pending))
    if not features:
        return
    for actor, row in tx.instances(case_id).items():
        if row["capability"] != history.GENERAL or not owns_diagnostic_task(tx, case_id, actor):
            continue
        task = row["task_id"]
        if any(r["device"] == device and r["feature"] is None
               for r in tx.ledger_entries(case_id, task)):
            tx.ensure_ledger_features(case_id, task, features)


def publish_features(tx, graph, device, added):
    """Join on existing task scope even when the topology hint is already known."""
    case_id = graph.case_id
    visible = None
    for actor, row in tx.instances(case_id).items():
        if row["capability"] != history.GENERAL or row["status"] == "DONE":
            continue
        task_id = row["task_id"]
        scoped = {name: oid for name, (oid, task) in added.items()
                  if task_id == (task or ROOT_TASK)}
        entries = [entry for entry in tx.ledger_entries(case_id, task_id)
                   if entry["device"] == device]
        if entries and owns_diagnostic_task(tx, case_id, actor):
            if visible is None:
                _, select = source_lookup(tx, tx.get(case_id), allow_text=True)
                visible = select(graph)
            ensure_visible_features(tx, case_id, task_id, {device}, visible)
            # A pre-closed expected feature gets no new PENDING row. Notify its
            # owner on the same visible delta without forwarding another task's OID.
            closed = {e["feature"] for e in entries
                      if not e.get("question") and e["status"] in {"INVESTIGATED", "IRRELEVANT"}}
            if closed.intersection(added):
                for _, name in visible_features({device}, visible):
                    if name in closed and name in added:
                        scoped.setdefault(name, None)
        if not scoped:
            continue
        sources = set(scoped.values())
        seq = tx.record(case_id, kind="feature_discovered", device=device,
                        added_features=sorted(scoped),
                        **({"observation_id": sources.pop()}
                           if len(sources) == 1 and None not in sources else {}))
        tx.enqueue(case_id, actor, seq)


def confirmed_material_features(tx, case_id, actor, origins, *, retry=False):
    """Detect only confirmed window slices bound to this actor's original feedback."""
    from anthill.context.working_set_facts import feedback_material
    from anthill.evidence.capture import is_configuration_source
    from anthill.network.feature_detector import detect_features
    from anthill.topology.feature_enrichment import confirmed_features
    from anthill.topology.versions import topology_version

    legacy, modern = set(), set()
    for origin in origins:
        turn, ordinal, _ = origin
        action = tx.actions(case_id, turn)[ordinal]
        (modern if "feedback" in action else legacy).add(origin)
    initial = tx.topology(case_id)
    transition, failed = confirmed_features(tx, case_id, actor, legacy, retry=retry) if legacy else (None, set())
    graph = tx.topology(case_id)
    task_id = tx.instances(case_id)[actor]["task_id"]
    detected, sources = {}, {}
    for origin in sorted(modern):
        try:
            turn, ordinal, pin = origin
            action = tx.actions(case_id, turn)[ordinal]
            if (action["actor"] != actor or action["ordinal"] != ordinal
                    or action["outcome"] != "EXECUTED"):
                raise ValueError("Invalid material origin")
            _, oid, left, right = pin.split(":")
            left, right = int(left), int(right)
            row = tx.observation(case_id, oid)
            if row is None or not is_configuration_source(row):
                continue
            match = next(((meta, text) for meta, text in feedback_material(action)
                          if meta["observation_id"] == oid
                          and meta["start_byte"] <= left < right <= meta["end_byte"]), None)
            if match is None:
                raise ValueError("Unbound delivered material")
            meta, text = match
            raw = next(r for r in row.outputs if r.stream == meta["stream"])
            if raw.digest != meta["_archive_digest"]:
                raise ValueError("Changed material source")
            data = text.encode()[left-meta["start_byte"]:right-meta["start_byte"]]
            store = tx.raw_outputs(case_id)
            archive = store.read_range(raw.digest, raw.captured_bytes, left, right,
                                       observation_window=True).data
            if archive != data:
                raise ValueError("Changed delivered material")
            # Resolve the start from the authenticated line index, without reading
            # bytes preceding the delivered window. Unavailable indexes fail closed.
            line_start = left == 0
            if not line_start and raw.index_digest and raw.total_lines:
                low, high = 1, raw.total_lines
                while low <= high:
                    middle = (low + high) // 2
                    start, _ = store.line_range(raw.digest, raw.captured_bytes, middle, middle,
                                                index_digest=raw.index_digest, total_lines=raw.total_lines)
                    if start == left:
                        line_start = True
                        break
                    if start < left:
                        low = middle + 1
                    else:
                        high = middle - 1
            # A partial window may start inside a description or end inside a
            # longer command. Neither fragment establishes a complete command.
            complete = data
            if not line_start:
                _, separator, complete = complete.partition(b"\n")
                if not separator:
                    complete = b""
            if right < raw.captured_bytes and complete and not complete.endswith(b"\n"):
                complete = complete.rpartition(b"\n")[0]
            device = row.device.upper()
            detected.setdefault(device, {})
            for name in detect_features(complete.decode()):
                detected.setdefault(device, {}).setdefault(name, oid)
                sources.setdefault(device, {}).setdefault(name, []).append(
                    {"task_id": task_id, "actor": actor, "origin": list(origin)})
        except Exception:
            logging.exception("Configuration discovery failed for %s", origin)
            failed.add(origin)
    for device, features in detected.items():
        graph = merge_features(tx, graph, device, features, task_id=task_id, sources=sources.get(device))
    first, last = (topology_version(g.model_dump(mode="json")) for g in (initial, graph))
    transition = [first, last] if first != last else None
    return transition, failed


def retry_features(tx, case_id, authorize, *, turn=None):
    """One pass after this turn's actions, or over durable gaps on explicit restart."""
    pending, staged = tx.feature_backlog(case_id)
    if not pending and not staged:
        return
    owner, limits = tx.execution(case_id)
    rows = tx.instances(case_id)
    if (rows[owner]["status"] == "DONE" or time() >= limits["deadline"]
            or not authorize(tx, case_id, owner, "menu", "read_observation")):
        return
    if turn:
        reader, _, _ = tx.turn(case_id, turn)
        actors = [reader]
        # Only newly published nodes and this delivery can have failed a merge.
        affected = set()
        for action in tx.actions(case_id, turn):
            if action["name"] != "record_topology" or action["outcome"] != "EXECUTED":
                continue
            if "feedback" in action:
                affected.update(node.upper() for node in action["feedback"].get("nodes", ()))
            else:  # Replay a turn committed before the ToolFeedback migration.
                affected.update(op["id"].upper() for op in action["result"].get("_operations", ())
                                if op.get("changed"))
    else:
        actors = pending.keys() & rows.keys()
        affected = staged
    for actor in actors:
        delivered = {}
        for _, receipt in tx.actor_events(case_id, actor, kinds=("material_delivered",)):
            for origin in receipt.get("origins", ()):
                if origin[2].startswith("window:") and origin[2] in receipt.get("raw_spans", ()):
                    delivered.setdefault(tuple(origin), receipt["turn"])
        if turn and staged:
            for (_, _, pin), first in delivered.items():
                if first == turn and (source := tx.observation(case_id, pin.split(":")[1])):
                    affected.add(source.device.upper())
        windows = {o for o in pending.get(actor, ())
                   if o in delivered and (not turn or delivered[o] == turn)}
        if not windows or time() >= limits["deadline"]:
            continue
        try:
            with tx.savepoint():
                _, failed = confirmed_material_features(tx, case_id, actor, windows, retry=True)
                if failed != windows:
                    tx.record(case_id, kind="pending_feature_detection", actor=actor,
                              origins=sorted(pending[actor] - (windows - failed)))
        except Exception:
            logging.exception("Configuration recovery failed for %s", actor)
    if staged & affected:
        graph = tx.topology(case_id)
        for device in sorted(staged & affected):
            if time() >= limits["deadline"]:
                break
            graph = merge_features(tx, graph, device)
