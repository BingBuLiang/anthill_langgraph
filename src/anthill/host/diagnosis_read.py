"""Host admission and L2 processing for a Diagnosis read."""

from collections.abc import Callable, Collection
from dataclasses import dataclass

from anthill.host.budget import reservation_key
from anthill.network.selectors import bind_unique_afi
from anthill.evidence.references import ReferenceIssue
from anthill.evidence.references import canonical_ref
from anthill.evidence.feedback import ReadFeedback
from anthill.agents.reads import DiagnosisReadProposal
from anthill.evidence.status import EvidenceReadStatus
from anthill.evidence.errors import ObservationProcessingError
from anthill.network.reads import ReadRequest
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
