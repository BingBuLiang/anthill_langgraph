"""Post-commit, serialized static collection. Never synthesize an Agent action."""

import asyncio
import logging
from uuid import uuid4

from anthill.case.records import CaseStatus, current_epochs
from anthill.contracts.errors import DomainError
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.budget import BudgetResource, reservation_key, reserve_tool, settle_tool
from anthill.host.exceptions import BudgetExceeded
from anthill.host.time_budget import allowance, finalizing, now
from anthill.network.reads import ReadRequest
from anthill.network.static_reads import complete_stdout, static_facts
from anthill.network.tools import list_commands
from anthill.topology.collection import missing_commands


async def collect_device(case_id, event, *, store, read_gateway, read_seconds):
    facts = event.get("runtime_facts") or {}
    epochs = facts.get("static_epochs")
    if not epochs or event["feedback"].get("truncated"):
        return
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        trigger = tx.observation(case_id, facts["observation_id"])
        if not trigger or trigger.device not in case.task.readable_devices:
            return
        device = trigger.device
        gateway = read_gateway(case, InMemoryObservationStore(), "host")
        if gateway.supports_refresh:
            return
        catalog = list_commands(case, device, gateway)
        # A durable intent also prevents automatic retries after uncertain dispatch.
        events = tx.diagnosis_events(case_id)
        attempted = {
            e["command"]
            for e in events
            if e["kind"] == "topology_read_started"
            and e["device"] == device
            and e["epochs"] == epochs
        }
        attempted.add(trigger.command)
        ids = {o.observation_id: o.command for o in tx.observations(case_id) if o.device == device}
        for e in events:
            prior = static_facts(e, epochs)
            if prior and prior["observation_id"] in ids:
                attempted.add(ids[prior["observation_id"]])
    for command in missing_commands(catalog, attempted):
        identity = "topology:" + uuid4().hex
        key = reservation_key(case_id, identity)
        try:
            request, _ = gateway.admit_cli_request(
                ReadRequest(
                    case_id=case_id,
                    request_id=identity,
                    device=device,
                    command=command,
                )
            )
            with store.transaction() as tx:
                limits = tx.execution(case_id)[1]
                seconds = allowance(limits, now())
                if read_seconds is not None:
                    seconds = min(seconds, read_seconds)
                if (
                    seconds <= 0
                    or finalizing(limits, now())
                    or tx.get(case_id) != case
                    or case.status != CaseStatus.RUNNING
                    or current_epochs(tx, case_id).model_dump() != epochs
                ):
                    return
                reserve_tool(tx, case_id, {BudgetResource.NETWORK_READ: 1}, key)
                tx.record(
                    case_id,
                    kind="topology_read_started",
                    device=device,
                    command=command,
                    trigger=trigger.observation_id,
                    epochs=epochs,
                    reservation=key,
                )
        except BudgetExceeded:
            return
        except DomainError:
            continue
        result = None
        try:
            async with asyncio.timeout(seconds):
                result = await gateway.read(request, timeout_seconds=seconds)
        except Exception:
            logging.exception("Host topology read failed for %s", identity)
        finally:
            with store.transaction() as tx:
                _publish(tx, case, epochs, gateway, request, result, key)


def _publish(tx, case, epochs, gateway, request, result, key):
    case_id = case.case_id
    if result is None and gateway.was_dispatched(request.request_id):
        tx.record(case_id, kind="topology_read_unconfirmed", reservation=key)
        return
    count = 0
    if result:
        count = int(
            result.dispatched if result.dispatched is not None else result.executor is not None
        )
    settle_tool(tx, case_id, key, {BudgetResource.NETWORK_READ: count})
    if not result or tx.get(case_id) != case or current_epochs(tx, case_id).model_dump() != epochs:
        tx.record(case_id, kind="topology_read_unavailable", reservation=key)
        return
    observation = tx.register_acquisition(request, result)
    raw = complete_stdout(observation, result)
    metadata = {}
    if raw:
        try:
            stamp = tx.raw_outputs(case_id).archive_stamp(raw.digest, raw.captured_bytes)
            metadata = dict(static_epochs=epochs, _archive_stamp=list(stamp))
        except RawOutputError:
            pass
    tx.record(
        case_id,
        kind="topology_capture",
        reservation=key,
        epochs=epochs,
        observation_id=observation.observation_id,
        **metadata,
    )
