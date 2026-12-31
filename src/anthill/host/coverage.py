"""Host checks for investigation scope, ledger integrity and complete closure."""

from functools import partial
from uuid import uuid4

from anthill.case.ledger import (
    LedgerEntry,
    UpdateLedger,
    coverage_pending,
    handoff_devices,
    ledger_issue,
    staged_features,
    visible_features,
)
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import window_ref
from anthill.evidence.capture import is_configuration_source
from anthill.evidence.sources import authorized_source, material, verified_restore
from anthill.host.budget import BudgetResource, reserve_tool
from anthill.host.policy import authorized_observation_stdout
from anthill.host.history import SCOPING
from anthill.host.instances import ROOT_TASK
from anthill.host.tools import tool_arguments
from anthill.topology.query import source_lookup


def _pending_source(tx, case, event, devices, delivered):
    from anthill.context.working_set_facts import feedback_material

    legacy = "feedback" not in event
    if legacy:
        result = event["result"]
        if (not result.get("text") or result.get("raw_delivery", "ATTACHED") != "ATTACHED"
                or result.get("status") in {"FAILED", "ALREADY_VISIBLE"}):
            return
        if result.get("material_ref") != window_ref(
                result["observation_id"], result["start_byte"], result["end_byte"]):
            raise RuntimeError("Invalid legacy configuration window")
        windows = [(result, result["text"])]
    else:
        feedback = event["feedback"]
        observation = event["name"] == "read_observation"
        facts = event.get("runtime_facts") or {}
        if observation:
            expected = len(feedback.get("segments") or [])
            if expected != len(facts.get("segments") or []):
                raise RuntimeError("Unbound read feedback")
        else:
            expected = int(bool(feedback.get("text") or facts.get("material_ref")))
        windows = list(feedback_material(event))
        if len(windows) != expected or any(
                row["observation_id"] != feedback.get("observation_id") for row, _ in windows):
            raise RuntimeError("Unbound read feedback")

    for row, text in windows:
        if (event["actor"], event["turn"], event["ordinal"], row["material_ref"]) in delivered:
            continue
        source = tx.observation(case.case_id, row["observation_id"])
        if source is None:
            raise RuntimeError("Missing read source")
        if source.device.upper() not in devices or not is_configuration_source(source):
            continue
        if legacy:
            if verified_restore(tx, case.case_id, row, material=None) is None:
                raise RuntimeError("Unverified legacy configuration window")
            return source
        stream = row["stream"]
        raw = next((r for r in source.outputs if r.stream == stream), None)
        allowed = (authorized_observation_stdout(case, source) if observation and stream == "stdout"
                   else authorized_source(case, source, stream))
        if (not allowed or raw is None or raw.digest != row["_archive_digest"]
                or row["end_byte"] > raw.captured_bytes):
            raise RuntimeError("Unverified configuration source")
        reserve_tool(tx, case.case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes},
                     uuid4().hex, settle=True)
        data = tx.raw_outputs(case.case_id).read_range(
            raw.digest, raw.captured_bytes, row["start_byte"], row["end_byte"],
            observation_window=observation,
        ).data
        if data != text.encode():
            raise RuntimeError("Changed configuration window")
        return source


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
            source = _pending_source(tx, case, event, devices, delivered)
            if source is None:
                continue
            peer = instances[reader]
            if peer["status"] == "SUSPENDED":
                guidance = (f"Use inform to ask {peer['capability']} to review pending "
                            f"configuration feedback on {source.device}.")
                if hypothesis := peer["hypothesis_id"]:
                    guidance += f" If there are multiple verifiers, use request for {hypothesis}."
                return guidance
            return f"Await delivery of configuration feedback on {source.device}."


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
    # Only committed owner updates count. The original arguments survive ledger loss.
    replies = {}
    for event in journal:
        if (event["kind"] != "action" or event["actor"] != actor
                or event["name"] != "update_ledger" or event["outcome"] != "EXECUTED"
                or event.get("feedback", {}).get("status") not in ("UPDATED", "UNCHANGED")):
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
        devices.update(item.device.strip().upper() for item in batch.updates if item.device)
    if not devices <= readable:
        raise ValueError("UNVERIFIED_DEVICE")
    return devices


def orphan_devices(tx, case_id, task):
    if task is None:
        return set()
    rows = tx.ledger_entries(case_id, task)
    return {r["device"] for r in rows} - {r["device"] for r in rows if r["feature"] is None}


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
        except (KeyError, IndexError, ValueError) as exc:
            raise ContractViolation("LEDGER_SCOPE_UNVERIFIED") from exc
        if missing <= devices:
            tx.ensure_ledger_devices(case_id, task, missing)
            return
    raise ContractViolation("LEDGER_SCOPE_UNVERIFIED")


def _sync_gap(tx, case, instances, devices, graph, visible, expected, actual):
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
        features = staged_features(tx, case, device, pending)
        if node is None:
            # Only the topology merge is outstanding. Restore missing ledger rows below.
            expected.update(features)
            continue
        for _, name in features:
            _, task = pending[name]
            # Discovery and enrollment are independent. An existing fact already
            # synchronized here can still be awaiting another task's supplement.
            own = task in (None, ROOT_TASK) or any(
                hit["task_id"] in (None, ROOT_TASK) for hit in sources.get(name, ())
            )
            if own or (device, name) not in expected or (device, name) not in actual:
                return f"Detected features on {device} have not been synchronized."


def complete_coverage(tx, case_id, actor, instances, journal, allow_text):
    """Restore deterministic defaults before reading all rows, including GDA additions."""
    case = tx.get(case_id)
    graph = tx.topology(case_id)
    try:
        devices = _scope(tx, case_id, actor, journal, graph, case.task.readable_devices)
        try:
            if allow_text and (work := _pending_config(tx, case, actor, instances, journal, devices)):
                return None, work
        except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
            raise RuntimeError("Invalid pending material journal") from exc
        _, select = source_lookup(tx, case, allow_text)
        visible = select(graph)
        rows = tx.ledger_entries(case_id, ROOT_TASK)
        actual = {(row["device"], row["feature"]) for row in rows if not row.get("question")}
        expected = set(visible_features(devices, visible))
        gap = _sync_gap(tx, case, instances, devices, graph,
                        visible if allow_text else None, expected, actual)
    except (KeyError, IndexError, ValueError):
        return [], "The investigation scope or a pending configuration window cannot be verified."

    if any(d not in devices and (d, None) not in actual for d, _ in actual):
        return rows, "An orphaned ledger entry is outside the verified investigation scope."
    missing_devices = {d for d in devices if (d, None) not in actual}
    missing_features = expected - actual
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
    pending = coverage_pending(rows)
    if pending:
        first = pending[0]
        name = f"{first['item_id']} {first['device']}"
        if first["feature"]:
            name += f" / {first['feature']}"
        return rows, f"{name} is {pending[0]['status']}. Investigate or justify exclusion."
    resolve = partial(material, allow_model_raw_output=allow_text)
    entries = (
        LedgerEntry.model_validate({k: v for k, v in row.items() if k != "observation_refs"})
        for row in rows
    )
    if issue := ledger_issue(tx, case_id, actor, entries, visible, resolve):
        item, error = issue
        name = f"{item.item_id} {item.device}" + (f" / {item.feature}" if item.feature else "")
        return rows, " ".join(filter(None, (name, error.ref, error.guidance)))
    return rows, None
