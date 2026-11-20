"""Turn successful, scoped observations into versioned network facts."""

from pydantic import Field, ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    ObservationStatus,
)
from anthill.contracts.errors import (
    ContractViolation,
    ObservationProcessingError,
    UnsupportedCapability,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest
from anthill.evidence.coverage import can_prove_absence
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import (
    BgpRouteCapability,
    BgpRouteScope,
    CapabilityRegistry,
    RoutePrefix,
)


class BgpRouteEntry(StrictModel):
    prefix: RoutePrefix


class BgpRouteResponse(StrictModel):
    """Normalized selected routes and coverage reported by the adapter."""

    scope: BgpRouteScope
    routes: list[BgpRouteEntry]
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


class InterpretationResult(StrictModel):
    status: EvidenceReadStatus
    coverage: Coverage | None = None
    records: tuple[EvidenceRecord, ...] = ()


class ObservationInterpreter:
    def __init__(self, capabilities: CapabilityRegistry) -> None:
        self._capabilities = capabilities

    def interpret(
        self, request: ReadRequest, observation: ObservationRecord
    ) -> tuple[EvidenceRecord, ...]:
        """Return the facts supported by this observation."""
        return self.interpret_result(request, observation).records

    def interpret_result(
        self, request: ReadRequest, observation: ObservationRecord
    ) -> InterpretationResult:
        """Expose coverage and acquisition status even when no fact can be issued."""
        if not observation.matches_request(request):
            raise ObservationProcessingError(observation.observation_id, "request mismatch")
        if observation.status is not ObservationStatus.SUCCEEDED:
            status = {
                ObservationStatus.PERMISSION_DENIED: EvidenceReadStatus.BLOCKED,
                ObservationStatus.UNSUPPORTED: EvidenceReadStatus.UNSUPPORTED,
            }.get(observation.status, EvidenceReadStatus.ERROR)
            return InterpretationResult(status=status)
        if observation.error_code is not None:
            raise ObservationProcessingError(observation.observation_id, "unexpected tool error")

        try:
            capability = self._capabilities.get(request.operation)
        except UnsupportedCapability as exc:
            raise ObservationProcessingError(
                observation.observation_id, "no registered interpreter"
            ) from exc
        if not isinstance(capability, BgpRouteCapability):
            raise ObservationProcessingError(
                observation.observation_id, "no registered interpreter"
            )
        if not observation.payload:
            return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE)

        try:
            scope = capability.requested_scope(request)
            body = BgpRouteResponse.model_validate(observation.payload)
        except (ContractViolation, ValidationError) as exc:
            raise ObservationProcessingError(
                observation.observation_id, "invalid BGP route response or request"
            ) from exc

        if body.scope != scope or any(route.prefix != scope.prefix for route in body.routes):
            raise ObservationProcessingError(
                observation.observation_id, "response outside the exact route scope"
            )

        coverage = Coverage(
            domain=body.scope.domain,
            completeness=body.completeness,
            negative_proof=capability.negative_proof,
        )
        present = bool(body.routes)
        if not present and not can_prove_absence(coverage, scope.domain):
            return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE, coverage=coverage)

        record = EvidenceRecord(
            evidence_id=f"ev:{observation.observation_id}:bgp-route",
            observation_id=observation.observation_id,
            case_id=observation.case_id,
            subject_key=scope.domain,
            fact={"prefix": str(scope.prefix), "present": present},
            coverage=coverage,
            version=VersionAnchor(
                observed_at=observation.collected_at,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
            ),
            origin=EvidenceOrigin.OBSERVED_STATE,
            parser_version=capability.parser_version,
            semantic_model_version=capability.semantic_model_version,
        )
        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return InterpretationResult(status=status, coverage=coverage, records=(record,))
