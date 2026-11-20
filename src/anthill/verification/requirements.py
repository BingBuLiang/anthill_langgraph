"""Evidence requirements and query options for the first verification predicates."""

from collections.abc import Iterable
from enum import StrEnum

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import EvidenceOrigin, NegativeProofStatus
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.network import ReadScope
from anthill.evidence.applicability import EvidenceApplicability, assess_applicability
from anthill.evidence.coverage import can_prove_absence
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.args import EqualsArgs, ExistsArgs
from anthill.verification.objects import BgpPeerIdentity, BgpRouteIdentity, ObjectSchemaRegistry
from anthill.verification.predicates import build_first_registry


class RequirementRole(StrEnum):
    MANDATORY = "MANDATORY"
    ALTERNATIVE = "ALTERNATIVE"
    CONDITIONAL = "CONDITIONAL"
    OPTIONAL = "OPTIONAL"
    UNRESOLVED_BINDING = "UNRESOLVED_BINDING"


class EvidenceNeed(StrictModel):
    need_id: str = Field(min_length=1)
    role: RequirementRole
    evidence_kind: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)


class EvidenceQueryOption(StrictModel):
    """One supported read that may satisfy any of the listed needs."""

    operation: str = Field(min_length=1)
    device: str = Field(min_length=1)
    scope: ReadScope
    args: dict[str, str] = Field(default_factory=dict)
    need_ids: list[str] = Field(min_length=1)


class EvidenceRequirementPlan(StrictModel):
    """Proof conditions and the acquisition gaps worth considering now.

    A need is satisfied when qualifying evidence exists for that individual
    condition. A checker still has to evaluate joint applicability and truth.
    """

    positive_proof_needs: list[EvidenceNeed] = Field(default_factory=list)
    negative_proof_needs: list[EvidenceNeed] = Field(default_factory=list)
    satisfied_needs: dict[str, list[str]] = Field(default_factory=dict)
    missing_needs: list[EvidenceNeed] = Field(default_factory=list)
    query_options: list[EvidenceQueryOption] = Field(default_factory=list)
    unresolved_reason: str | None = None


class EvidenceRequirementResolver:
    """Resolve proof conditions using active evidence and registered read capabilities."""

    def __init__(self, capabilities: CapabilityRegistry) -> None:
        self._capabilities = capabilities
        self._objects = ObjectSchemaRegistry()
        self._predicates = build_first_registry(self._objects)

    def resolve(
        self,
        claim: AtomicClaim,
        evaluation: EvaluationContext,
        *,
        case_id: str,
        evidence: Iterable[EvidenceRecord] = (),
        parser_version: str | None = None,
    ) -> EvidenceRequirementPlan:
        """Build a plan from active ledger records without executing a query."""
        subject = self._objects.validate_claim(claim)
        _, args = self._predicates.validate(claim)
        if isinstance(subject, BgpRouteIdentity) and isinstance(args, ExistsArgs):
            return self._resolve_route(subject, args, evaluation, case_id, evidence, parser_version)
        if isinstance(subject, BgpPeerIdentity) and isinstance(args, EqualsArgs):
            need = EvidenceNeed(
                need_id="bgp_peer.session_state",
                role=RequirementRole.MANDATORY,
                evidence_kind="BGP_PEER_SESSION_STATE",
                reason="Observe the exact peer session state in the applicable context.",
            )
            return EvidenceRequirementPlan(
                positive_proof_needs=[need],
                negative_proof_needs=[need],
                missing_needs=[need],
                unresolved_reason="No supported read provides peer session-state evidence.",
            )
        raise ContractViolation(f"no evidence requirement contract for {claim.predicate.value}")

    def _resolve_route(
        self,
        subject: BgpRouteIdentity,
        args: ExistsArgs,
        evaluation: EvaluationContext,
        case_id: str,
        evidence: Iterable[EvidenceRecord],
        parser_version: str | None,
    ) -> EvidenceRequirementPlan:
        witness = EvidenceNeed(
            need_id="bgp_route.witness",
            role=RequirementRole.MANDATORY,
            evidence_kind="BGP_ROUTE_WITNESS",
            reason=f"Observe an exact route match with selection={args.selection}.",
        )
        absence = EvidenceNeed(
            need_id="bgp_route.absence",
            role=RequirementRole.MANDATORY,
            evidence_kind="BGP_ROUTE_ABSENCE",
            reason=f"Confirm no matching path with selection={args.selection} in the complete "
            "closed-world domain.",
        )
        if args.selection != BgpRouteCapability.selection:
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[witness, absence],
                unresolved_reason=f"No route evidence contract covers selection={args.selection}.",
            )

        capability = self._route_capability()
        if parser_version is None and capability is not None:
            parser_version = capability.parser_version

        satisfied: dict[str, list[str]] = {}
        prefix = str(subject.prefix)
        domain = subject.domain
        for record in evidence:
            if (
                record.origin is not EvidenceOrigin.OBSERVED_STATE
                or record.coverage.domain != domain
                or record.fact.get("prefix") != prefix
                or assess_applicability(
                    record,
                    evaluation,
                    case_id=case_id,
                    subject_key=domain,
                    parser_version=parser_version,
                )
                is not EvidenceApplicability.APPLICABLE
            ):
                continue
            present = record.fact.get("present")
            if present is True:
                satisfied.setdefault(witness.need_id, []).append(record.evidence_id)
            elif present is False and can_prove_absence(record.coverage, domain):
                satisfied.setdefault(absence.need_id, []).append(record.evidence_id)

        if satisfied:
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                satisfied_needs={need_id: sorted(set(ids)) for need_id, ids in satisfied.items()},
            )

        if not evaluation.config_epoch or not evaluation.state_epoch:
            binding = EvidenceNeed(
                need_id="evaluation.epochs",
                role=RequirementRole.UNRESOLVED_BINDING,
                evidence_kind="EVALUATION_EPOCHS",
                reason="Bind the target config and state epochs before reusing route evidence.",
            )
            witness = witness.model_copy(update={"depends_on": [binding.need_id]})
            absence = absence.model_copy(update={"depends_on": [binding.need_id]})
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[binding],
                unresolved_reason=binding.reason,
            )

        query_options, reason = self._route_query(
            subject, evaluation, parser_version, capability, witness, absence
        )
        return EvidenceRequirementPlan(
            positive_proof_needs=[witness],
            negative_proof_needs=[absence],
            missing_needs=[witness, absence],
            query_options=query_options,
            unresolved_reason=reason,
        )

    def _route_capability(self) -> BgpRouteCapability | None:
        try:
            capability = self._capabilities.get(READ_BGP_ROUTE)
        except UnsupportedCapability:
            return None
        return capability if isinstance(capability, BgpRouteCapability) else None

    @staticmethod
    def _route_query(
        subject: BgpRouteIdentity,
        evaluation: EvaluationContext,
        parser_version: str | None,
        capability: BgpRouteCapability | None,
        witness: EvidenceNeed,
        absence: EvidenceNeed,
    ) -> tuple[list[EvidenceQueryOption], str | None]:
        if evaluation.target_time is not None:
            return [], "The live route capability cannot read a fixed target timestamp."
        if capability is None:
            return [], "No supported capability can read the exact selected route."
        if (
            capability.parser_version != parser_version
            or capability.semantic_model_version != evaluation.checker_model_version
        ):
            return [], "The route capability does not match the target parser or semantic model."

        need_ids = [witness.need_id]
        if capability.negative_proof is NegativeProofStatus.CLOSED_WORLD:
            need_ids.append(absence.need_id)
        option = EvidenceQueryOption(
            operation=capability.operation,
            device=subject.device,
            scope=ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi, table=subject.table),
            args={"prefix": str(subject.prefix)},
            need_ids=need_ids,
        )
        return [option], None
