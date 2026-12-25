"""CLI tool parameters, command discovery and execution feedback."""

import logging
from difflib import SequenceMatcher
from json import loads
from sqlite3 import DatabaseError
from time import time
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, JsonValue

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.observations import (
    InMemoryObservationStore,
    ObservationRecord,
    ObservationStatus,
)
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.host.budget import BudgetResource, charge, reservation_key, reserve_tool, settle_tool
from anthill.host.history import delivered_requests
from anthill.host.policy import require_current_basis
from anthill.host.tools import tool_failure
from anthill.network.acquisition import AcquisitionResult
from anthill.network.errors import CliCommandDenied
from anthill.network.reads import ReadRequest
from anthill.reasoning.records import Text as HypothesisRef

Text = Annotated[str, Field(min_length=1, max_length=1600, pattern=r"\S")]

_Device = Annotated[Text, Field(description="Device ID in the readable scope.")]
_RefreshReason = Annotated[
    Text | None,
    Field(description="Explain why the prior observation is insufficient. Omit to allow reuse."),
]
_READ_PURPOSE = "What this read should clarify and why it matters."


class ListCommands(StrictModel):
    """Discover exact authorized static replay commands for one readable device.
    No command is run. A catalog entry does not guarantee usable output."""

    device: _Device


class CliReadProposal(StrictModel):
    """Read authorized CLI output. Check raw_delivery if text is missing. Command errors
    and empty responses leave network state unknown. Select citable lines with record_evidence."""

    device: _Device
    command: Text = Field(description="One permitted read-only command for this device.")
    purpose: Text = Field(description=_READ_PURPOSE)
    refresh_reason: _RefreshReason = None


def list_commands(case, device: str, gateway) -> list[str]:
    """Return the authorized static replay catalog for one admitted device."""
    commands = gateway.replay_commands(
        device,
        case_id=case.case_id,
        authorized=(device in case.task.readable_devices),
        permits=None,
    )
    if commands is None:
        raise ContractViolation("STATIC_REPLAY_CATALOG_UNAVAILABLE")
    return list(commands)


class ReadFeedback(StrictModel):
    """Execution feedback for one read, including cached observations."""

    request: ReadRequest
    observation_id: str
    status: ObservationStatus
    error_code: str | None = None
    truncated: bool
    adapter_calls: int = Field(ge=0, le=1)
    physical_reads: int | None = Field(default=None, ge=0, le=1)
    reused: bool = False


def read_feedback(
    observation: ObservationRecord, request: ReadRequest, *, reused=False,
    acquisition: AcquisitionResult | None = None,
) -> ReadFeedback:
    error = observation.error or (acquisition.archive_error if acquisition else None)
    command = acquisition.cli_status if acquisition else None
    if not error and command in {"COMMAND_ERROR", "EMPTY_OUTPUT"}:
        error = command
    return ReadFeedback(
        request=request,
        observation_id=observation.observation_id,
        status=observation.status,
        truncated=(acquisition.truncated if acquisition else False)
                  or any(ref.truncated for ref in observation.outputs),
        error_code=error,
        adapter_calls=int(acquisition is not None and acquisition.executor is not None and not reused),
        reused=reused,
        physical_reads=(0 if reused else int(acquisition.dispatched)
                        if acquisition and acquisition.dispatched is not None else None),
    )


_HypothesisRefs = Annotated[
    tuple[HypothesisRef, ...],
    Field(max_length=4, description="Use current delivered versions (H1@1). "
          "For verification use exact versions assigned by open requests."),
]


_CLI_OUTPUT = (
    f"Return full command output up to {MAX_WINDOW_BYTES} bytes, otherwise the first window. "
    "If output_complete is false, check guidance. For the next page pass continuation "
    "to read_observation with a purpose, keeping the explicit range unchanged. "
    "Repeating read_cli does not advance. Failed, empty or incomplete output cannot prove absence."
)

STATIC_CLI_DESCRIPTION = (
    "Retrieve the specified device's previously captured output for an exact command "
    "in the authorized static replay catalog. Only device state captured for this experiment "
    "is available. "
    "Repeating a command on that device returns the same captured state even if purpose changes. "
    f"{_CLI_OUTPUT} Use record_evidence to save relevant lines by observation ID."
)


class AttributedRead(CliReadProposal):
    __doc__ = (
        "Read or reuse authorized CLI output. Check status and cli_status. "
        "If text is missing, check raw_delivery. "
        + _CLI_OUTPUT
    )

    hypothesis_refs: _HypothesisRefs = ()


def prepare_read(tx, case_id, actor, proposal: AttributedRead, *,
                 read_gateway, read_access, read_seconds, deliver_stdout, associate):
    """Return the external operation and its transactional completion callback."""
    require_current_basis(tx, case_id, actor, topology=False)
    case = tx.get(case_id)
    request_id = f"read:{uuid4().hex}"
    observations = InMemoryObservationStore()
    gateway = read_gateway(case, observations, actor)
    _, refresh = read_access(tx, case_id, actor, gateway=gateway)
    instance = tx.instances(case_id)[actor]
    if not refresh and "refresh_reason" in proposal.model_fields_set:
        raise tool_failure("UNSUPPORTED_FIELD", "refresh_reason",
                           "This environment is static. Omit refresh_reason and reuse its observations.")
    if instance["task_id"] is None and "hypothesis_refs" in proposal.model_fields_set:
        raise tool_failure("UNSUPPORTED_FIELD", "hypothesis_refs",
                           "No diagnostic task is assigned. Omit hypothesis_refs.")
    requests = delivered_requests(tx, case_id, actor) & tx.relations(case_id).keys()
    binding = next(iter(requests)) if len(requests) == 1 else None
    try:
        request, _ = gateway.admit_cli_request(ReadRequest(
            case_id=case_id, request_id=request_id, device=proposal.device,
            command=proposal.command, task_ref=binding,
        ))
    except CliCommandDenied as exc:
        if exc.code == "COMMAND_FAMILY_DENIED" and not refresh:
            exc.allowed_commands = gateway.replay_commands(
                proposal.device, case_id=case_id,
                authorized=(proposal.device in case.task.readable_devices), permits=None,
            ) or ()
        raise
    attribute = associate(tx, case_id, actor, proposal, instance["capability"], binding)
    seconds = max(0, tx.execution(case_id)[1]["deadline"] - time())
    if read_seconds is not None:
        seconds = min(seconds, read_seconds)

    def reusable(current):
        # Observation records do not carry version anchors; never guess freshness.
        return None

    if not proposal.refresh_reason and (previous := reusable(tx)) is not None:
        async def load():
            return previous

        def commit_reuse(fresh, value, error):
            if error or value is None:
                return {"status": error}
            if reusable(fresh) != previous:
                raise ContractViolation("READ_REUSE_INVALIDATED")
            if not attribute(fresh, previous.observation_id):
                return {"observation_id": previous.observation_id, "status": "READ_CONTEXT_CHANGED"}
            result = read_feedback(previous, request, reused=True).model_dump(mode="json")
            return deliver_stdout(fresh, case_id, actor, previous, result)

        return load, commit_reuse

    reservation = reservation_key(case_id, request_id)
    reserve_tool(tx, case_id, {BudgetResource.NETWORK_READ: 1}, reservation)

    async def run():
        return await gateway.read(request, timeout_seconds=seconds)

    def commit(fresh, value, error):
        if value is None:
            if gateway.was_dispatched(request_id):
                fresh.record(case_id, kind="read_unconfirmed", actor=actor,
                             turn=fresh.instances(case_id)[actor]["turn"], reservation=reservation)
                return {"status": error, "usage_uncertain": True}
            count, observation = 0, None
        else:
            if not isinstance(value, AcquisitionResult) or value.request_id != request.request_id:
                raise ContractViolation("OBSERVATION_REQUEST_MISMATCH")
            count = int(value.dispatched) if value.dispatched is not None else int(value.executor is not None)
            observation = value
        settle_tool(fresh, case_id, reservation, {BudgetResource.NETWORK_READ: count})
        # A valid adapter response fixes usage even if local publication fails.
        try:
            with fresh.savepoint():
                return publish(fresh, observation, error)
        except DatabaseError:
            logging.exception("Storage failure publishing read %s", request_id)
            return {"status": "STORAGE_ERROR"}
        except Exception:
            logging.exception("Could not publish read %s", request_id)
            return {"status": "TOOL_ERROR"}

    def publish(fresh, observation, error):
        current_case = fresh.get(case_id)
        if current_case.revision != case.revision or current_case.task != case.task:
            fresh.record(case_id, kind="read_context_changed", actor=actor,
                         acquisition_id=observation.acquisition_id if observation is not None else None,
                         reason_code="MODEL_CASE_CONTEXT_CHANGED")
            return {"status": "MODEL_CASE_CONTEXT_CHANGED"}
        if observation is None:
            return {"status": error or "READ_FAILED"}
        acquisition = observation
        observation = fresh.register_acquisition(request, acquisition)
        if error:
            return {"status": error}
        result = read_feedback(observation, request, acquisition=acquisition).model_dump(mode="json")
        if not attribute(fresh, observation.observation_id):
            return {"observation_id": result["observation_id"], "status": "READ_CONTEXT_CHANGED"}
        return deliver_stdout(fresh, case_id, actor, observation, result)
    return run, commit


def new_observation(result):
    """A new usable network read, independent of transport or archive success."""
    return bool(
        result.get("observation_id") and result.get("status") == "SUCCEEDED"
        and result.get("cli_status") in {None, "OUTPUT_PRESENT"}
        and not result.get("error_code") and not result.get("reused")
        and result.get("raw_delivery") != "ALREADY_VISIBLE"
        and (result.get("adapter_calls") if result.get("physical_reads") is None
             else result["physical_reads"])
    )


def denied_cli_key(event, calls):
    """Compare deterministic admission failures, not failed output or network facts."""
    if (event["name"], event["outcome"], event.get("reason_code")) != (
        "read_cli", "REJECTED", "COMMAND_FAMILY_DENIED",
    ):
        return None
    try:
        args = loads(calls[event["turn"], event["ordinal"]]["function"]["arguments"])
        detail = event["detail"][0]
        command = " ".join(args["command"].split())
        return (detail["device"], command, tuple(detail["allowed_commands"]))
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def catalog(tx, case_id, actor, device, *, read_gateway):
    case = tx.get(case_id)
    if device not in case.task.readable_devices:
        raise PermissionDenied("DEVICE_OUTSIDE_SCOPE")
    gateway = read_gateway(case, InMemoryObservationStore(), actor)
    return list_commands(case, device, gateway)


def commands(tx, case_id, actor, query: ListCommands, *, catalog):
    device = query.device.upper()
    commands = catalog(tx, case_id, actor, device)
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    return {"device": device, "commands": commands, "coverage": "AUTHORIZED_STATIC_REPLAY_CATALOG"}


def cli_admission_issue(
    exc: Exception, *, requested: str | None = None,
) -> dict[str, JsonValue] | None:
    """Return only the command choices already admitted by the read-only gateway."""
    if not isinstance(exc, CliCommandDenied):
        return None
    reason = exc.reason
    if requested is not None and exc.allowed_commands:
        # Only surface a wider capture when this exact device lists the base command.
        base, pipe, _ = requested.partition("|")
        wider = next((cmd for cmd in exc.allowed_commands
                      if pipe and cmd.casefold() == base.strip().casefold()), None)
        reason = (
            f"The filtered command is unavailable on {exc.device}. The catalog lists '{wider}' "
            "without the filter. You can locate captured text with search_observations when available."
            if wider else f"Choose an exact command listed for {exc.device}."
        )
    return {
        "stage": "HOST_ADMISSION",
        "code": exc.code,
        "reason": reason,
        "device": exc.device,
        "allowed_commands": list(exc.allowed_commands),
    }


def cli_rejection(error, args):
    asked = args.get("command")
    issue = cli_admission_issue(error, requested=asked)
    assert issue is not None
    available = issue["allowed_commands"]
    issue["field_path"] = "command"
    guidance = "Choose a permitted read-only query or investigate through another available source."
    result = {"status": "REJECTED", "code": "COMMAND_NOT_SUPPORTED"}
    if available and asked:
        base = asked.partition("|")[0].casefold().split()

        def proximity(command):
            tokens = command.casefold().split()
            prefix = 0
            for a, b in zip(base, tokens, strict=False):
                if a != b:
                    break
                prefix += 1
            return prefix, tokens == base[:len(tokens)], SequenceMatcher(None, base, tokens).ratio()

        ranked = sorted(available, key=proximity, reverse=True)[:4]
        issue["allowed_commands"] = ranked
        best = proximity(ranked[0])
        closest = [cmd for cmd in ranked if proximity(cmd) == best]
        result.update(requested_command=asked, closest_authorized_commands=closest)
        guidance = "Use an exact command from the authorized replay catalog."
        prefix, complete, _ = best
        if complete and prefix < len(base):
            suffix = " ".join(asked.partition("|")[0].split()[prefix:])
            guidance += f" The suffix {suffix!r} is unavailable for this capture."
        elif complete and "|" in asked:
            guidance += " The filter is unavailable. The unfiltered capture is listed."
        elif len(available) > len(ranked):
            guidance += " list_commands shows the full catalog for this device."
    result["guidance"] = guidance
    issue["guidance"] = ("Compare the requested command with closest_authorized_commands "
                         "in the replay result." if available else guidance)
    return {"outcome": "REJECTED", "reason_code": error.code, "detail": [issue], "result": result}


PERMISSION_GUIDANCE = {
    "DEVICE_OUTSIDE_SCOPE": "Choose a device in readable_devices and an authorized operation.",
}
