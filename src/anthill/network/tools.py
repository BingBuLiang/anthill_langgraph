"""CLI tool parameters, command discovery and execution feedback."""

from typing import Annotated

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord, ObservationStatus
from anthill.network.reads import ReadRequest

Text = Annotated[str, Field(min_length=1, max_length=1600, pattern=r"\S")]

_Device = Annotated[Text, Field(description="Device ID in the readable scope.")]
_RefreshReason = Annotated[
    Text | None,
    Field(description="Explain why the prior observation is insufficient. Omit to allow reuse."),
]
_READ_PURPOSE = "What this read should clarify and why it matters."


class ListCommands(StrictModel):
    """List authorized commands for one device in the available catalog. This does not
    execute a command."""

    device: _Device


class CliReadProposal(StrictModel):
    """Read authorized CLI output. Check raw_delivery for stdout availability. Command errors
    and empty responses leave network state unknown."""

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
    observation: ObservationRecord, request: ReadRequest, *, reused=False
) -> ReadFeedback:
    payload = observation.payload
    command = payload.get("cli_status")
    error = observation.error_code or observation.raw_archive_error or payload.get("query_warning")
    if not error and command in {"COMMAND_ERROR", "EMPTY_OUTPUT"}:
        error = command
    return ReadFeedback(
        request=request,
        observation_id=observation.observation_id,
        status=observation.status,
        truncated=observation.truncated,
        error_code=error,
        adapter_calls=int(not reused and observation.executor is not None),
        reused=reused,
        physical_reads=0 if reused else observation.query_dispatched,
    )
