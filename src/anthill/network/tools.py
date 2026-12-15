"""Read-only command discovery, request admission and observation interpretation."""

from typing import Annotated

from pydantic import Field, JsonValue

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.errors import ObservationProcessingError
from anthill.evidence.feedback import ReadFeedback
from anthill.evidence.interpreter import InterpretationResult, ObservationInterpreter
from anthill.evidence.status import EvidenceReadStatus
from anthill.network.errors import CliCommandDenied
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import READ_CLI, ReadRequest, ReadScope
from anthill.network.selectors import bind_unique_afi
from anthill.reasoning.records import Text

_Device = Annotated[Text, Field(description="Device ID in the readable scope.")]
_RefreshReason = Annotated[
    Text | None,
    Field(description="Explain why the prior observation is insufficient. Omit to allow reuse."),
]
_HypothesisRefs = Annotated[
    tuple[Text, ...],
    Field(max_length=4, description="Current delivered hyp: references. For verification use assigned versions only."),
]
_READ_PURPOSE = "What this read should clarify and why it matters."


class DiagnosisReadProposal(StrictModel):
    """Read authorized structured network state. Check status, coverage and truncation. Failed
    or incomplete reads cannot establish absence."""

    device: _Device
    operation: Text = Field(description="Supported structured operation for this device.")
    scope: ReadScope = Field(
        ReadScope(), description="Protocol and table selectors required by the operation.",
    )
    args: dict[str, JsonValue] = Field(
        default_factory=dict, max_length=16,
        description="Operation-specific arguments, excluding device and scope.",
    )
    purpose: Text = Field(description=_READ_PURPOSE)
    refresh_reason: _RefreshReason = None
    hypothesis_refs: _HypothesisRefs = ()
    evidence_refs: tuple[Text, ...] = Field(
        default=(), max_length=12,
        description="Delivered material references motivating this read.",
    )


class ListCommands(StrictModel):
    """List authorized commands for one device in the static replay catalog. This does not
    execute a command."""

    device: _Device


class CliReadProposal(StrictModel):
    """Read authorized CLI output. Check raw_delivery for stdout availability. Command errors
    and empty responses leave network state unknown."""

    device: _Device
    command: Text = Field(description="One permitted read-only command for this device.")
    purpose: Text = Field(description=_READ_PURPOSE)
    refresh_reason: _RefreshReason = None
    hypothesis_refs: _HypothesisRefs = ()


def list_commands(case, device: str, gateway) -> list[str]:
    """Return the authorized static replay catalog for one admitted device."""
    commands = gateway.replay_commands(
        device, case_id=case.case_id, authorized=case.task.can_read(device), permits=None,
    )
    if commands is None:
        raise ContractViolation("STATIC_REPLAY_CATALOG_UNAVAILABLE")
    return list(commands)


def admit_read(case, request_id: str, proposal: CliReadProposal | DiagnosisReadProposal,
               *, binding, gateway, operations, check, tool_failure) -> ReadRequest:
    """Validate the exact request and restrict CLI denial hints to authorized commands."""
    case_id = case.case_id
    if isinstance(proposal, CliReadProposal):
        request = ReadRequest(
            case_id=case_id, request_id=request_id, device=proposal.device, operation=READ_CLI,
            args={"command": proposal.command}, task_ref=binding,
        )
        check(case.task, request)
        try:
            request, _ = gateway.admit_cli_request(request)
        except CliCommandDenied as error:
            if error.code != "COMMAND_FAMILY_DENIED":
                raise
            commands = gateway.replay_commands(
                error.device, case_id=case_id, authorized=case.task.can_read(error.device), permits=None,
            ) or ()
            # The underlying reason may quote the raw catalog; never leak filtered choices through it.
            if commands != error.allowed_commands:
                raise CliCommandDenied(
                    code=error.code, device=error.device, allowed_commands=commands,
                    reason="The command is not supported by this device's current read-only CLI policy.",
                ) from error
            raise
    else:
        if proposal.operation == READ_CLI:
            raise PermissionDenied("USE_READ_CLI")
        request = bind_unique_afi(ReadRequest(
            case_id=case_id, request_id=request_id, device=proposal.device.upper(),
            operation=proposal.operation, scope=proposal.scope, args=proposal.args, task_ref=binding,
        ))
        check(case.task, request)
        if proposal.operation not in operations:
            raise tool_failure(
                "OPERATION_NOT_SUPPORTED", "operation",
                "Choose a supported structured operation: " + ", ".join(sorted(operations)) + ".",
            )
        gateway.validate_request(request)
    # The request is context, never an access grant.
    check(case.task, request)
    return request


async def execute_read(
    gateway: GatekeepingReadGateway, request: ReadRequest, interpreter: ObservationInterpreter,
    *, remaining_seconds: float | None,
) -> tuple[ReadFeedback, InterpretationResult]:
    """Bind interpreted feedback and physical read counts to the admitted request."""
    observation = await gateway.read(request, timeout_seconds=remaining_seconds)
    try:
        result = interpreter.interpret_result(request, observation)
    except ObservationProcessingError:
        result = InterpretationResult(
            status=EvidenceReadStatus.ERROR, error_code="OBSERVATION_PROCESSING_ERROR",
        )
    adapter_calls = int(observation.executor is not None)
    return ReadFeedback(
        request=request,
        observation_id=observation.observation_id,
        status=observation.status,
        truncated=observation.truncated,
        evidence_status=result.status,
        coverage=result.coverage,
        evidence_refs=tuple(row.evidence_id for row in result.records),
        error_code=result.error_code,
        capture_scope=observation.payload.get("capture_scope"),
        adapter_calls=adapter_calls,
        physical_reads=(
            int(observation.query_dispatched)
            if observation.query_dispatched is not None else None if adapter_calls else 0
        ),
    ), result
