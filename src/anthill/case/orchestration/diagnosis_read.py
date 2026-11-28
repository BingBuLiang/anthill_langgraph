"""Host admission and L2 processing for a Diagnosis read."""

from collections.abc import Collection
from dataclasses import dataclass
from ipaddress import ip_address

from anthill.case.admission import reservation_key
from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import read_option_key
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import ContextEpochs, ContextPack, EpochMatch, ReadFeedback
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal
from anthill.contracts.enums import BudgetResource, EvidenceReadStatus
from anthill.contracts.errors import BudgetExceeded, ContractViolation, ObservationProcessingError
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.evidence.interpreter import InterpretationResult, ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.gateway import GatekeepingReadGateway


@dataclass(frozen=True, slots=True)
class AdmittedDiagnosisRead:
    request: ReadRequest
    gateway: GatekeepingReadGateway
    observations: InMemoryObservationStore

    @property
    def lease(self) -> str:
        return reservation_key(self.request.case_id, self.request.request_id)

    async def execute(
        self, interpreter: ObservationInterpreter, *, remaining_seconds: float | None,
    ) -> tuple[ReadFeedback, InterpretationResult]:
        observation = await self.gateway.read(self.request, timeout_seconds=remaining_seconds)
        try:
            result = interpreter.interpret_result(self.request, observation)
        except ObservationProcessingError:
            result = InterpretationResult(
                status=EvidenceReadStatus.ERROR, error_code="OBSERVATION_PROCESSING_ERROR",
            )
        adapter_calls = int(observation.executor is not None)
        return ReadFeedback(
            request=self.request,
            observation_id=observation.observation_id,
            status=observation.status,
            truncated=observation.truncated,
            evidence_status=result.status,
            coverage=result.coverage,
            evidence_refs=tuple(row.evidence_id for row in result.records),
            error_code=result.error_code,
            adapter_calls=adapter_calls,
            physical_reads=(
                int(observation.query_dispatched)
                if observation.query_dispatched is not None else None if adapter_calls else 0
            ),
        ), result


def known_peer_ips_from_summary(observation, request: ReadRequest) -> tuple[str, ...] | None:
    """Extract only a fully parsed, complete, same-scope summary; None means unavailable."""
    if (
        not observation.matches_request(request)
        or observation.status.value != "SUCCEEDED"
        or observation.normalization_status != "READY"
        or observation.raw_archive_status == "FAILED"
        or observation.truncated
    ):
        return None
    payload = observation.payload
    if (
        payload.get("vrf") != request.scope.vrf
        or payload.get("afi_safi") != f"{request.scope.afi_safi}-unicast"
        or payload.get("completeness") != "COMPLETE"
        or not isinstance(payload.get("peers"), list)
    ):
        return None
    peers = []
    for row in payload["peers"]:
        if not isinstance(row, dict) or not isinstance(row.get("peer"), str):
            return None
        try:
            address = ip_address(row["peer"])
        except ValueError:
            return None
        expected = {"ipv4": 4, "ipv6": 6}.get(request.scope.afi_safi)
        if address.version != expected or str(address) != row["peer"]:
            return None
        peers.append(row["peer"])
    return tuple(sorted(set(peers)))


class RawObservationAlreadyAvailable(ContractViolation):
    def __init__(self, request: ReadRequest) -> None:
        super().__init__(
            "RAW_OBSERVATION_ALREADY_AVAILABLE: use current observation or explain the resample"
        )
        self.request = request


class DiagnosisReadAlreadyObserved(ContractViolation):
    def __init__(self, evidence_refs: tuple[str, ...]) -> None:
        super().__init__("DIAGNOSIS_READ_ALREADY_OBSERVED: use current evidence or explain the resample")
        self.evidence_refs = evidence_refs


def admit_diagnosis_read(
    *,
    case: CaseRecord,
    proposal: DiagnosisReadProposal,
    context: ContextPack,
    hypothesis_refs: Collection[str],
    budget: BudgetLedger | None,
    gateway: GatekeepingReadGateway,
    observations: InMemoryObservationStore,
    remaining_seconds: float | None,
    active_evidence_ids: frozenset[str],
    read_evidence: dict[tuple[str, str | None, str | None], tuple[str, ...]],
    task_ref: str | None = None,
) -> AdmittedDiagnosisRead:
    if remaining_seconds is not None and remaining_seconds <= 0:
        raise ContractViolation("DIAGNOSIS_READ_DEADLINE")
    if not set(proposal.hypothesis_refs) <= set(hypothesis_refs):
        raise ContractViolation("DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS")
    if not set(proposal.evidence_refs) <= {
        row.evidence_id for row in context.evidence_summary
        if row.active and row.epoch_match is not EpochMatch.MISMATCH
    }:
        raise ContractViolation("DIAGNOSIS_READ_INVALID_EVIDENCE_REF")
    request = ReadRequest(
        case_id=case.case_id,
        request_id=f"diagnosis-read:{case.case_id}:{case.revision + 1}",
        device=proposal.device.upper(),
        operation=proposal.operation,
        scope=proposal.scope,
        args=proposal.args,
        task_ref=task_ref,
    )
    gateway.validate_request(request)
    key = diagnosis_read_key(request, context.target_epochs)
    refs = read_evidence.get(key)
    if refs is not None and not proposal.refresh_reason and set(refs) <= active_evidence_ids:
        raise DiagnosisReadAlreadyObserved(refs)
    if budget is not None and budget.available(BudgetResource.NETWORK_READ) <= 0:
        raise BudgetExceeded("NETWORK_READ_BUDGET_EXHAUSTED")
    return AdmittedDiagnosisRead(request, gateway, observations)


def diagnosis_read_key(
    request: ReadRequest, epochs: ContextEpochs,
) -> tuple[str, str | None, str | None]:
    return read_option_key(request), epochs.config_epoch, epochs.state_epoch


def admit_cli_read(
    *,
    case: CaseRecord,
    proposal: CliReadProposal,
    context: ContextPack,
    hypothesis_refs: Collection[str],
    budget: BudgetLedger | None,
    gateway: GatekeepingReadGateway,
    observations: InMemoryObservationStore,
    remaining_seconds: float | None,
    raw_reads: dict[tuple[str, str | None, str | None], str],
    task_ref: str | None = None,
) -> AdmittedDiagnosisRead:
    """Validate and admit a general-purpose `read_cli` proposal."""
    if remaining_seconds is not None and remaining_seconds <= 0:
        raise ContractViolation("DIAGNOSIS_READ_DEADLINE")
    if not set(proposal.hypothesis_refs) <= set(hypothesis_refs):
        raise ContractViolation("DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS")
    raw_request = ReadRequest(
        case_id=case.case_id,
        request_id=f"diagnosis-cli:{case.case_id}:{case.revision + 1}",
        device=proposal.device.upper(),
        operation=READ_CLI,
        args={"command": proposal.command},
        task_ref=task_ref,
    )
    request, _ = gateway.admit_cli_request(raw_request)
    key = diagnosis_read_key(request, context.target_epochs)
    if key in raw_reads and not proposal.refresh_reason:
        raise RawObservationAlreadyAvailable(request)
    if budget is not None and budget.available(BudgetResource.NETWORK_READ) <= 0:
        raise BudgetExceeded("NETWORK_READ_BUDGET_EXHAUSTED")
    return AdmittedDiagnosisRead(request, gateway, observations)
