"""Complete-only checks within the Host's terminal action transaction."""

from functools import partial

from anthill.case.ledger import (
    LedgerEntry,
    UpdateLedger,
    handoff_devices,
    ledger_issue,
    visible_features,
)
from anthill.case.records import current_epochs
from anthill.evidence.sources import material
from anthill.host.history import SCOPING
from anthill.host.instances import ROOT_TASK
from anthill.host.tools import tool_arguments
from anthill.topology.query import source_lookup


def outstanding_work(tx, case_id, actor, instances):
    """A claimed turn spans inference, external reads and the uncommitted action suffix."""
    related = {key for key, row in instances.items() if row["task_id"] == ROOT_TASK}
    for rid, (caller, callee) in tx.relations(case_id).items():
        if caller in related or callee in related:
            return f"Request {rid} is still open. Await its report or cancel it if obsolete."
    for _, event in tx.pending(case_id, actor):
        if event["kind"] == "feature_discovered":
            return f"Review the new features on {event['device']} before finishing."
        if event["kind"] == "closed":
            return f"Review the outcome of {event['request_id']} before finishing."
        if event.get("message_id"):
            message = tx.message(case_id, event["message_id"])
            if message["primitive"] in {"INFORM", "REPORT", "HANDOFF"}:
                return f"Review the incoming {message['primitive']} before finishing."
    for key, row in instances.items():
        turn = row["turn"]
        if key == actor or not turn or row["status"] == "DONE":
            continue
        # Scoping works on behalf of the root without its own diagnostic task.
        if key not in related and not (row["task_id"] is None and row["capability"] == SCOPING):
            continue
        _, reply, _ = tx.turn(case_id, turn)
        if reply is None or len(tx.actions(case_id, turn)) < len(reply["tool_calls"]):
            return "Investigation is still in progress. Await and review its findings."


def _scope(tx, case_id, actor, journal, graph, readable):
    pins = tx.tasks(case_id)[ROOT_TASK]
    if not any(e["kind"] == "started" and e["actor"] == actor for e in journal):
        # An early INFORM can create an empty task before the actual transfer.
        if not any(
            event["kind"] == "sent"
            and (msg := tx.message(case_id, event["message_id"]))["primitive"] == "HANDOFF"
            and tuple(msg["references"]) == pins
            for _, event in tx.confirmed(case_id, actor)
        ):
            raise ValueError("UNVERIFIED_HANDOFF")
    accepted = set(pins)
    archive = {pin: row for e in journal if e["kind"] == "topology_archived"
               for pin, row in e["entities"].items() if pin in accepted}
    devices = handoff_devices(graph, pins, readable, archived=archive)
    # Only committed owner updates count. The original arguments survive ledger loss.
    replies = {}
    for event in journal:
        if (event["kind"] != "action" or event["actor"] != actor
                or event["name"] != "update_ledger" or event["outcome"] != "EXECUTED"):
            continue
        turn = event["turn"]
        if turn not in replies:
            owner, reply, _ = tx.turn(case_id, turn)
            if owner != actor or reply is None:
                raise ValueError("UNVERIFIED_UPDATE")
            replies[turn] = reply["tool_calls"]
        call = replies[turn][event["ordinal"]]
        _, args = tool_arguments(call, {"update_ledger"})
        batch = UpdateLedger.model_validate(args)
        devices.update(item.device.strip().upper() for item in batch.items)
    if not devices <= readable:
        raise ValueError("UNVERIFIED_DEVICE")
    return devices


def _sync_gap(tx, case_id, instances, devices):
    windows, staged = tx.feature_backlog(case_id)
    for reader, origins in windows.items():
        if instances[reader]["task_id"] not in (None, ROOT_TASK):
            continue
        for _, _, pin in origins:
            source = tx.observation(case_id, pin.split(":")[1])
            if source is None:
                return "A pending configuration window cannot be verified."
            if source.device.upper() in devices:
                return f"Configuration feature detection is incomplete on {source.device}."
    for device in sorted(staged & devices):
        staged_features = tx.pending_features(case_id, device)
        if any(task in (None, ROOT_TASK) for _, task in staged_features.values()):
            return f"Detected features on {device} have not been synchronized."


def complete_coverage(tx, case_id, actor, instances, journal, allow_text):
    """Restore deterministic defaults before reading all rows, including GDA additions."""
    case = tx.get(case_id)
    graph = tx.topology(case_id)
    try:
        devices = _scope(tx, case_id, actor, journal, graph, case.task.readable_devices)
        gap = _sync_gap(tx, case_id, instances, devices)
    except (KeyError, IndexError, ValueError):
        return [], "The investigation scope or a pending configuration window cannot be verified."

    epochs = current_epochs(tx, case_id)
    _, select = source_lookup(tx, case, epochs, allow_text)
    visible = select(graph)
    rows = tx.ledger_entries(case_id, ROOT_TASK)
    actual = {(row["device"], row["feature"]) for row in rows}
    missing_devices = {d for d in devices if (d, None) not in actual}
    missing_features = set(visible_features(devices, visible)) - actual
    if missing_devices or missing_features:
        tx.ensure_ledger_devices(case_id, ROOT_TASK, missing_devices)
        tx.ensure_ledger_features(case_id, ROOT_TASK, missing_features)
        rows = tx.ledger_entries(case_id, ROOT_TASK)
        if missing_devices:
            gap = f"Review restored PENDING device {min(missing_devices)}."
        else:
            device, feature = min(missing_features)
            gap = f"Review restored PENDING feature {device} / {feature}."
    if gap:
        return rows, gap
    for row in rows:
        if row["status"] not in {"INVESTIGATED", "IRRELEVANT"}:
            name = row["device"] + (f" / {row['feature']}" if row["feature"] else "")
            return rows, f"{name} is {row['status']}. Investigate or justify exclusion."
    resolve = partial(material, epochs=epochs, allow_model_raw_output=allow_text)
    entries = (LedgerEntry.model_validate(row) for row in rows)
    if issue := ledger_issue(tx, case_id, actor, entries, visible, resolve):
        item, error = issue
        name = item.device + (f" / {item.feature}" if item.feature else "")
        return rows, " ".join(filter(None, (name, error.ref, error.guidance)))
    return rows, None
