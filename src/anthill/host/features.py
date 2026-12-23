"""Host-side synchronization of confirmed configuration discoveries."""

import logging
from time import time

from anthill.case.ledger import ensure_visible_features, staged_features, visible_features
from anthill.case.records import current_epochs
from anthill.host import history
from anthill.host.instances import ROOT_TASK
from anthill.host.policy import owns_diagnostic_task
from anthill.topology.feature_enrichment import merge_features
from anthill.topology.query import source_lookup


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
                _, select = source_lookup(tx, tx.get(case_id), current_epochs(tx, case_id),
                                          allow_text=True)
                visible = select(graph)
            ensure_visible_features(tx, case_id, task_id, {device}, visible)
            # A pre-closed expected feature gets no new PENDING row. Notify its
            # owner on the same visible delta without forwarding another task's OID.
            closed = {e["feature"] for e in entries
                      if e["status"] in {"INVESTIGATED", "IRRELEVANT"}}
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
        affected = {op["id"].upper() for action in tx.actions(case_id, turn)
                    if action["name"] == "record_topology" and action["outcome"] == "EXECUTED"
                    for op in action["result"].get("_operations", ()) if op.get("changed")}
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
                _, failed = history.confirmed_features(tx, case_id, actor, windows, retry=True)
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
