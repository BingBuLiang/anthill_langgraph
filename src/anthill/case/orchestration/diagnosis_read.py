"""Host admission and L2 processing for a Diagnosis read."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from ipaddress import ip_address, ip_network

from anthill.case.budget import BudgetLedger, reservation_key
from anthill.case.orchestration.verification_admission import read_option_key
from anthill.case.references import ReferenceIssue, canonical_ref
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import ContextEpochs, ReadFeedback
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal
from anthill.contracts.enums import BudgetResource, EvidenceReadStatus, ObservationStatus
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
    reused_from: ReadFeedback | None = None
    hypothesis_refs: tuple[str, ...] = ()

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
            capture_scope=observation.payload.get("capture_scope"),
            adapter_calls=adapter_calls,
            physical_reads=(
                int(observation.query_dispatched)
                if observation.query_dispatched is not None else None if adapter_calls else 0
            ),
        ), result


class DiagnosisReadAlreadyObserved(ContractViolation):
    def __init__(self, evidence_refs: tuple[str, ...]) -> None:
        super().__init__("DIAGNOSIS_READ_ALREADY_OBSERVED: use current evidence or request a new sample")
        self.evidence_refs = evidence_refs


def reusable_read_feedback(
    cached: ReadFeedback | None, *, refresh_reason: str | None,
) -> ReadFeedback | None:
    """Return a prior capture that can satisfy the same read without a new sample."""
    if refresh_reason or cached is None:
        return None
    if cached.status is not ObservationStatus.SUCCEEDED or cached.truncated:
        return None
    if cached.evidence_status is EvidenceReadStatus.UNSUPPORTED:
        return None
    if cached.error_code == "DEVICE_OUTPUT_UNRECOGNISED":
        return None
    return cached


def unique_afi_from_prefix(value: object) -> str | None:
    """Return ipv4/ipv6 only when a legal address or prefix uniquely determines it."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        version = ip_network(text, strict=False).version if "/" in text else ip_address(text).version
    except ValueError:
        return None
    return f"ipv{version}"


def bind_unique_afi(request: ReadRequest) -> ReadRequest:
    """Fill missing AFI from a unique prefix; never guess VRF or overwrite a declared family."""
    family = unique_afi_from_prefix(request.args.get("prefix"))
    if family is None or request.scope.afi_safi is not None:
        return request
    return request.model_copy(update={
        "scope": request.scope.model_copy(update={"afi_safi": family}),
    })


def diagnosis_read_request(
    case_id: str, request_id: str, proposal: DiagnosisReadProposal, *, task_ref: str | None = None,
) -> ReadRequest:
    return bind_unique_afi(ReadRequest(
        case_id=case_id, request_id=request_id, device=proposal.device.upper(),
        operation=proposal.operation, scope=proposal.scope, args=proposal.args, task_ref=task_ref,
    ))


def bind_read_hypotheses(
    refs: tuple[str, ...],
    authorized: Collection[str],
    bind_version: Callable[[str, str], str] | None,
) -> tuple[str, ...]:
    """Validate each association without changing the native proposal."""
    accepted = []
    for i, ref in enumerate(refs):
        field = f"hypothesis_refs[{i}]"
        identity = canonical_ref(ref)
        if identity not in authorized:
            raise ReferenceIssue(
                "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, "",
                guidance="Use a hypothesis available to this role or omit the association.",
            )
        if ref != identity:
            stamp = ref.rpartition("@")[2]
            if not stamp.isascii() or not stamp.isdecimal() or stamp.startswith("0"):
                raise ReferenceIssue(
                    "HYPOTHESIS", "WRONG_TYPE", field, "",
                    guidance="Use the exact delivered version_ref with a positive snapshot version.",
                )
            if bind_version is None:
                raise ReferenceIssue(
                    "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, "",
                    guidance="This read has no authority to associate a versioned hypothesis.",
                )
            identity = bind_version(ref, field)
        accepted.append(identity)
    return tuple(dict.fromkeys(accepted))


def admit_diagnosis_read(
    *,
    case: CaseRecord,
    proposal: DiagnosisReadProposal,
    visible_evidence_ids: Collection[str],
    hypothesis_refs: Collection[str],
    budget: BudgetLedger | None,
    gateway: GatekeepingReadGateway,
    observations: InMemoryObservationStore,
    remaining_seconds: float | None,
    task_ref: str | None = None,
    bind_hypothesis_version: Callable[[str, str], str] | None = None,
) -> AdmittedDiagnosisRead:
    if remaining_seconds is not None and remaining_seconds <= 0:
        raise ContractViolation("DIAGNOSIS_READ_DEADLINE")
    bound = bind_read_hypotheses(proposal.hypothesis_refs, hypothesis_refs, bind_hypothesis_version)
    if not set(proposal.evidence_refs) <= set(visible_evidence_ids):
        raise ContractViolation("DIAGNOSIS_READ_INVALID_EVIDENCE_REF")
    request = diagnosis_read_request(
        case.case_id, f"diagnosis-read:{case.case_id}:{case.revision + 1}", proposal,
        task_ref=task_ref,
    )
    gateway.validate_request(request)
    if budget is not None and budget.available(BudgetResource.NETWORK_READ) <= 0:
        raise BudgetExceeded("NETWORK_READ_BUDGET_EXHAUSTED")
    return AdmittedDiagnosisRead(request, gateway, observations, hypothesis_refs=bound)


def diagnosis_read_key(
    request: ReadRequest, epochs: ContextEpochs,
) -> tuple[str, str | None, str | None]:
    return read_option_key(request), epochs.config_epoch, epochs.state_epoch


def admit_cli_read(
    *,
    case: CaseRecord,
    proposal: CliReadProposal,
    hypothesis_refs: Collection[str],
    budget: BudgetLedger | None,
    gateway: GatekeepingReadGateway,
    observations: InMemoryObservationStore,
    remaining_seconds: float | None,
    task_ref: str | None = None,
    bind_hypothesis_version: Callable[[str, str], str] | None = None,
) -> AdmittedDiagnosisRead:
    """Validate and admit a general-purpose `read_cli` proposal."""
    if remaining_seconds is not None and remaining_seconds <= 0:
        raise ContractViolation("DIAGNOSIS_READ_DEADLINE")
    bound = bind_read_hypotheses(proposal.hypothesis_refs, hypothesis_refs, bind_hypothesis_version)
    raw_request = ReadRequest(
        case_id=case.case_id,
        request_id=f"diagnosis-cli:{case.case_id}:{case.revision + 1}",
        device=proposal.device.upper(),
        operation=READ_CLI,
        args={"command": proposal.command},
        task_ref=task_ref,
    )
    request, _ = gateway.admit_cli_request(raw_request)
    if budget is not None and budget.available(BudgetResource.NETWORK_READ) <= 0:
        raise BudgetExceeded("NETWORK_READ_BUDGET_EXHAUSTED")
    return AdmittedDiagnosisRead(request, gateway, observations, hypothesis_refs=bound)
