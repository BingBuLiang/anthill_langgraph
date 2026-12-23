"""Host checks for investigation scope, ledger integrity and complete closure."""

from functools import partial

from anthill.case.ledger import (
    LedgerEntry,
    UpdateLedger,
    handoff_devices,
    ledger_issues,
    ledger_key,
    visible_features,
)
from anthill.case.records import current_epochs
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import window_ref
from anthill.evidence.capture import is_configuration_source
from anthill.evidence.sources import material, verified_restore
from anthill.host.history import SCOPING
from anthill.host.instances import ROOT_TASK
from anthill.host.policy import authorized_stdout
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


def _pending_config(tx, case, actor, instances, journal, devices):
    """WAIT and REPORT can suspend a reader before its next tool feedback."""
    readers = {
        key for key, row in instances.items()
        if key != actor and row["status"] in {"RUNNING", "SUSPENDED"}
        and (row["task_id"] == ROOT_TASK
             or (row["task_id"] is None and row["capability"] == SCOPING))
    }
    delivered = set()
    for event in reversed(journal):
        if not readers:
            break
        reader = event.get("actor")
        if reader not in readers:
            continue
        if event["kind"] == "response":
            readers.remove(reader)
        elif event["kind"] == "material_delivered":
            delivered.update((reader, turn, ordinal, pin)
                             for turn, ordinal, pin in event.get("origins", ())
                             if pin in event.get("raw_spans", ()))
        elif (event["kind"] == "action" and event["outcome"] == "EXECUTED"
              and event["name"] in {"read_cli", "read_observation"}):
            result = event["result"]
            if (not result.get("text") or result.get("raw_delivery", "ATTACHED") != "ATTACHED"
                    or result.get("status") in {"FAILED", "ALREADY_VISIBLE"}):
                continue
            oid = result["observation_id"]
            pin = window_ref(oid, result["start_byte"], result["end_byte"])
            if (result.get("material_ref") != pin
                    or (reader, event["turn"], event["ordinal"], pin) in delivered):
                continue
            source = tx.observation(case.case_id, oid)
            if (source is None or source.device.upper() not in devices
                    or not is_configuration_source(source)
                    or verified_restore(tx, case.case_id, result, material=None) is None):
                continue
            peer = instances[reader]
            if peer["status"] == "SUSPENDED":
                guidance = (f"Use inform to ask {peer['capability']} to review pending "
                            f"configuration feedback on {source.device}.")
                if hypothesis := peer["hypothesis_id"]:
                    guidance += f" If there are multiple verifiers, use request for {hypothesis}."
                return guidance
            return f"Await delivery of configuration feedback on {source.device}."


def _registered_devices(tx, case_id, task, journal):
    """Check committed receipts against immutable identities without replaying judgments."""
    tx.check_ledger(case_id, task)
    identities = {r["item_id"]: ledger_key(r) for r in tx.ledger_identities(case_id, task)}
    instances = tx.instances(case_id)
    devices = set()
    replies = {}
    ordinals = {}
    for event in journal:
        if event["kind"] != "action":
            continue
        turn = event.get("turn")
        expected = ordinals.get(turn, 0)
        ordinals[turn] = expected + 1
        if event["name"] != "update_ledger" or event["outcome"] != "EXECUTED":
            continue
        ordinal = event.get("ordinal")
        try:
            actor = event["actor"]
            instance = instances[actor]
            if instance["task_id"] != task:
                continue
            if turn not in replies:
                owner, reply, _ = tx.turn(case_id, turn)
                if owner != actor or reply is None or instance["hypothesis_id"] is not None:
                    raise ValueError
                if task == ROOT_TASK and tx.execution(case_id)[0] != actor:
                    raise ValueError
                replies[turn] = owner, reply["tool_calls"]
            owner, calls = replies[turn]
            if owner != actor or type(ordinal) is not int or ordinal != expected:
                raise ValueError
            _, args = tool_arguments(calls[ordinal], {"update_ledger"})
            batch = UpdateLedger.model_validate(args)
            ids = event["result"]["item_ids"]
            if not isinstance(ids, list) or len(set(ids)) != len(ids):
                raise ValueError
            for i, (item, item_id) in enumerate(zip(batch.items, ids, strict=True)):
                key = identities[item_id]
                if item.locator(i) != (item_id if item.item_id else key):
                    raise ValueError
                if key[0] == "DEVICE":
                    devices.add(key[1])
        except (KeyError, IndexError, TypeError, ValueError, ContractViolation) as exc:
            raise ContractViolation(f"LEDGER_RECEIPT_INCONSISTENT: {turn}/{ordinal}") from exc
    return devices


def verify_ledger_recovery(tx, case_id):
    journal = tx.diagnosis_events(case_id)
    for task in tx.tasks(case_id):
        _registered_devices(tx, case_id, task, journal)


def _scope(tx, case_id, actor, journal, graph, readable, *, before_input=False):
    pins = tx.tasks(case_id)[ROOT_TASK]
    if not any(e["kind"] == "started" and e["actor"] == actor for e in journal):
        # An early INFORM can create an empty task before the actual transfer.
        transfers = tx.confirmed(case_id, actor)
        if before_input:
            transfers.extend(tx.pending(case_id, actor))
        if not any(
            event["kind"] == "sent"
            and (msg := tx.message(case_id, event["message_id"]))["primitive"] == "HANDOFF"
            and tuple(msg["references"]) == pins
            for _, event in transfers
        ):
            raise ValueError("UNVERIFIED_HANDOFF")
    accepted = set(pins)
    archive = {pin: row for e in journal if e["kind"] == "topology_archived"
               for pin, row in e["entities"].items() if pin in accepted}
    devices = handoff_devices(graph, pins, readable, archived=archive)
    devices.update(_registered_devices(tx, case_id, ROOT_TASK, journal))
    if not devices <= readable:
        raise ValueError("UNVERIFIED_DEVICE")
    return devices


def orphan_devices(tx, case_id, task):
    if task is None:
        return set()
    rows = tx.ledger_entries(case_id, task)
    return {r["device"] for r in rows if r["scope"] == "DEVICE"} - {
        r["device"] for r in rows if r["feature"] is None
    }


def restore_ledger_devices(tx, case_id, task):
    """Repair only verified parents, before either GDA or HVA projects the task."""
    missing = orphan_devices(tx, case_id, task)
    if not missing:
        return
    owner, _ = tx.execution(case_id)
    if task == ROOT_TASK and tx.instances(case_id)[owner]["task_id"] == task:
        try:
            devices = _scope(tx, case_id, owner, tx.diagnosis_events(case_id),
                             tx.topology(case_id), tx.get(case_id).task.readable_devices,
                             before_input=True)
        except (KeyError, IndexError, ValueError, ContractViolation) as exc:
            raise ContractViolation("LEDGER_SCOPE_UNVERIFIED") from exc
        if missing <= devices:
            tx.ensure_ledger_devices(case_id, task, missing)
            return
    raise ContractViolation("LEDGER_SCOPE_UNVERIFIED")


def _sync_gap(tx, case, instances, devices, graph, visible, synchronized):
    case_id = case.case_id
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
    if visible is None:
        return
    for device in sorted(staged & devices):
        node = next((n for n in graph.nodes.values() if n.id.upper() == device
                     and not n.retracted and n.type.lower() != "interface"), None)
        if node and node.id not in visible.nodes:
            continue
        pending, sources = tx.pending_feature_snapshot(case_id, device)
        for name, (oid, task) in pending.items():
            source = tx.observation(case_id, oid)
            if (not authorized_stdout(case, source) or not is_configuration_source(source)
                    or source.device.upper() != device):
                continue
            # Discovery and enrollment are independent. An existing fact already
            # synchronized here can still be awaiting another task's supplement.
            own = task in (None, ROOT_TASK) or any(
                hit["task_id"] in (None, ROOT_TASK) for hit in sources.get(name, ())
            )
            if own or (device, name) not in synchronized:
                return f"Detected features on {device} have not been synchronized."


def complete_coverage(tx, case_id, actor, instances, journal, allow_text):
    """Restore deterministic defaults before reading all rows, including GDA additions."""
    case = tx.get(case_id)
    graph = tx.topology(case_id)
    try:
        devices = _scope(tx, case_id, actor, journal, graph, case.task.readable_devices)
        if allow_text and (work := _pending_config(tx, case, actor, instances, journal, devices)):
            return None, work
        epochs = current_epochs(tx, case_id)
        _, select = source_lookup(tx, case, epochs, allow_text)
        visible = select(graph)
        rows = tx.ledger_entries(case_id, ROOT_TASK)
        actual = {(row["device"], row["feature"]) for row in rows if row["scope"] == "DEVICE"}
        expected = set(visible_features(devices, visible))
        gap = _sync_gap(tx, case, instances, devices, graph,
                        visible if allow_text else None, expected & actual)
    except ContractViolation as exc:
        if not str(exc).startswith("LEDGER_"):
            raise
        return [], "Ledger consistency check failed. Verify the stored scope and receipts."
    except (KeyError, IndexError, ValueError):
        return [], "The investigation scope or a pending configuration window cannot be verified."

    if any(d not in devices and (d, None) not in actual for d, _ in actual):
        return rows, "An orphaned ledger entry is outside the verified investigation scope."
    missing_devices = {d for d in devices if (d, None) not in actual}
    missing_features = expected - actual
    identities = tx.ledger_identities(case_id, ROOT_TASK)
    missing = [r for r in identities if r["missing"]]
    if missing_devices or missing_features or missing:
        try:
            with tx.savepoint():
                tx.ensure_ledger_devices(case_id, ROOT_TASK, missing_devices)
                tx.ensure_ledger_features(case_id, ROOT_TASK, sorted(missing_features))
                tx.restore_ledger_progress(case_id, ROOT_TASK)
                rows = tx.ledger_entries(case_id, ROOT_TASK)
                restored_keys = {ledger_key(row) for row in rows}
                required = {ledger_key(r) for r in identities}
                required.update(("DEVICE", d, None) for d in devices)
                required.update(("DEVICE", d, f) for d, f in expected)
                if not required <= restored_keys:
                    raise ContractViolation("LEDGER_RESTORE_INCOMPLETE")
        except ContractViolation:
            if missing_devices:
                name = min(missing_devices)
            elif missing_features:
                name = " / ".join(min(missing_features))
            else:
                name = missing[0]["item_id"]
            return [], f"Ledger consistency error. Could not restore {name}. Check scope and retry."
    if gap:
        return rows, gap
    restored = {r["item_id"] for r in rows if r["scope"] == "DEVICE"
                and (r["device"], r["feature"]) not in actual}
    restored.update(r["item_id"] for r in missing)
    gap = _coverage_gap(tx, case_id, actor, rows, visible, epochs, allow_text)
    if restored:
        ids = ", ".join([row["item_id"] for row in rows if row["item_id"] in restored][:5])
        if len(restored) > 5:
            ids += f", {len(restored) - 5} more"
        gap = f"Restored as PENDING ({ids}). Recheck by ID. {gap}"
    return rows, gap


def _coverage_gap(tx, case_id, actor, rows, visible, epochs, allow_text):
    resolve = partial(material, epochs=epochs, allow_model_raw_output=allow_text)
    entries = [LedgerEntry.model_validate(row) for row in rows]
    problems = {}
    for item in entries:
        if item.status not in {"INVESTIGATED", "IRRELEVANT"}:
            problems[item.item_id] = "Continue investigation or justify exclusion."
    for item, error in ledger_issues(tx, case_id, actor, entries, visible, resolve):
        code = error.details.get("code", error.code)
        if code in {"REFERENCE_NOT_DELIVERED", "EVIDENCE_NOT_DELIVERED"}:
            problems[item.item_id] = f"{code}. Replace with delivered refs or clear refs to reopen."
        else:
            problems[item.item_id] = " ".join(filter(None, (error.ref, code, error.guidance)))
    if not problems:
        return None
    messages = []
    for item in entries:
        if item.item_id not in problems:
            continue
        name = " / ".join(filter(None, (item.device, item.feature)))
        label = f"{item.item_id} {item.scope} {name} is {item.status}."
        messages.append(f"{label} {problems[item.item_id]}")
        if len(messages) == 5:
            break
    if len(problems) > len(messages):
        count = len(problems) - len(messages)
        messages.append(f"{count} more blocking items omitted. Recheck after updates.")
    return " ".join(messages)
