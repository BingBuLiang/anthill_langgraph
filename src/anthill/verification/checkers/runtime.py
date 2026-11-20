"""Reference implementation of Anthill's Verification Runtime orchestration.

This module is intentionally *standalone*: its dataclasses/protocols are contract
examples, NOT claims that these APIs already exist in the anthill repository.
Replace the contracts with the project's actual models during integration.

Invariants:
  - Invalid claim schema is rejected, not reported as a network UNKNOWN.
  - The runtime never fetches live device state; it reads a pinned Ledger view.
  - Capability and evidence insufficiency fail closed to UNKNOWN.
  - Checker output is polarity-neutral; polarity is applied exactly once here.
  - Both support bits set means conflict (UNKNOWN), not TRUE or FALSE.
  - Findings are immutable and store immutable evidence/provenance references.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError


class TruthValue(StrEnum):
    TRUE = "TRUE"
    FALSE = "FALSE"
    UNKNOWN = "UNKNOWN"


class Polarity(StrEnum):
    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"


class SelectionStatus(StrEnum):
    READY = "READY"
    MISSING = "MISSING"
    INCOMPLETE = "INCOMPLETE"
    STALE = "STALE"
    AMBIGUOUS = "AMBIGUOUS"


class ClaimSchemaError(ValueError):
    """A structurally invalid claim; do not misreport as network UNKNOWN."""


class CheckerContractError(RuntimeError):
    """The checker/ledger violated their implementation contract."""


@dataclass(frozen=True, slots=True)
class AtomicClaim:
    claim_id: str
    case_id: str
    predicate: str
    object_data: Mapping[str, Any]
    args_data: Mapping[str, Any]
    polarity: Polarity = Polarity.POSITIVE


@dataclass(frozen=True, slots=True)
class EvaluationContext:
    case_id: str
    config_epoch: str
    state_epoch: str
    checker_model_version: str
    # A pinned upper bound for included observations; real Ledger selection
    # must enforce timestamp/epoch/applicability constraints consistently.
    observed_not_after: datetime


@dataclass(frozen=True, slots=True)
class EvidenceRequirement:
    subject_key: str
    kind: str
    require_complete_coverage: bool = False


@dataclass(frozen=True, slots=True)
class EvidenceSelection:
    status: SelectionStatus
    records: tuple[Any, ...] = ()
    selected_evidence_refs: tuple[str, ...] = ()
    missing_requirements: tuple[str, ...] = ()
    reason_code: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class CapabilityDecision:
    supported: bool
    reason_code: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class SupportBits:
    """Support for the *predicate*, BEFORE applying assertion polarity."""

    supports_true: bool = False
    supports_false: bool = False


@dataclass(frozen=True, slots=True)
class CheckerOutcome:
    bits: SupportBits
    # Evidence actually used to support/refute, distinct from selected evidence.
    proof_evidence_refs: tuple[str, ...] = ()
    reason_code: str | None = None
    detail: str | None = None
    missing_facts: tuple[str, ...] = ()
    trace: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VerificationFinding:
    finding_id: str
    claim_id: str
    case_id: str
    predicate: str
    polarity: Polarity
    predicate_truth: TruthValue
    assertion_truth: TruthValue
    support_bits: SupportBits
    selected_evidence_refs: tuple[str, ...]
    proof_evidence_refs: tuple[str, ...]
    missing_facts: tuple[str, ...]
    reason_code: str | None
    detail: str | None
    trace: tuple[str, ...]
    checker_model_version: str
    config_epoch: str
    state_epoch: str
    observed_not_after: datetime
    evaluated_at: datetime


@dataclass(frozen=True, slots=True)
class ResultRef:
    finding_id: str


class Checker(Protocol):
    def check(
        self,
        obj: BaseModel,
        args: BaseModel,
        selected: EvidenceSelection,
        context: EvaluationContext,
    ) -> CheckerOutcome: ...


class Capability(Protocol):
    def supports(
        self, obj: BaseModel, args: BaseModel, context: EvaluationContext
    ) -> CapabilityDecision: ...


@dataclass(frozen=True, slots=True)
class PredicateDefinition:
    name: str
    object_schema: type[BaseModel]
    args_schema: type[BaseModel]
    checker: Checker
    capability: Capability


class PredicateRegistry(Protocol):
    def lookup(self, predicate: str) -> PredicateDefinition | None: ...


class EvidenceRequirementResolver(Protocol):
    def resolve(
        self,
        predicate: str,
        obj: BaseModel,
        args: BaseModel,
        context: EvaluationContext,
    ) -> tuple[EvidenceRequirement, ...]: ...


class EvidenceLedger(Protocol):
    def select(
        self,
        requirements: tuple[EvidenceRequirement, ...],
        context: EvaluationContext,
    ) -> EvidenceSelection: ...


class FindingStore(Protocol):
    def put_if_absent(self, finding: VerificationFinding) -> ResultRef: ...


def predicate_truth(bits: SupportBits) -> TruthValue:
    if bits.supports_true and not bits.supports_false:
        return TruthValue.TRUE
    if bits.supports_false and not bits.supports_true:
        return TruthValue.FALSE
    # No support OR contradictory support; caller attaches a reason code.
    return TruthValue.UNKNOWN


def apply_polarity(truth: TruthValue, polarity: Polarity) -> TruthValue:
    if polarity is Polarity.POSITIVE or truth is TruthValue.UNKNOWN:
        return truth
    return TruthValue.FALSE if truth is TruthValue.TRUE else TruthValue.TRUE


def stable_finding_id(
    claim: AtomicClaim,
    ctx: EvaluationContext,
    outcome: CheckerOutcome,
    selected_refs: tuple[str, ...],
) -> str:
    # The identifier is stable for the same claim, evidence, epochs, and result;
    # evaluated_at is deliberately excluded to make retries idempotent.
    payload = {
        "claim": {
            "claim_id": claim.claim_id,
            "case_id": claim.case_id,
            "predicate": claim.predicate,
            "object": dict(claim.object_data),
            "args": dict(claim.args_data),
            "polarity": claim.polarity.value,
        },
        "context": {
            "config_epoch": ctx.config_epoch,
            "state_epoch": ctx.state_epoch,
            "checker_model_version": ctx.checker_model_version,
            "observed_not_after": ctx.observed_not_after.isoformat(),
        },
        "selected_refs": sorted(selected_refs),
        "outcome": {
            "bits": [outcome.bits.supports_true, outcome.bits.supports_false],
            "proof_refs": sorted(outcome.proof_evidence_refs),
            "reason_code": outcome.reason_code,
            "detail": outcome.detail,
            "missing_facts": sorted(outcome.missing_facts),
            "trace": list(outcome.trace),
        },
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "vf-" + sha256(encoded.encode("utf-8")).hexdigest()[:24]


class VerificationRuntime:
    def __init__(
        self,
        *,
        registry: PredicateRegistry,
        resolver: EvidenceRequirementResolver,
        ledger: EvidenceLedger,
        store: FindingStore,
    ) -> None:
        self.registry = registry
        self.resolver = resolver
        self.ledger = ledger
        self.store = store

    def verify(self, claim: AtomicClaim, context: EvaluationContext) -> ResultRef:
        if claim.case_id != context.case_id:
            raise ClaimSchemaError("claim.case_id must match EvaluationContext.case_id")
        if context.observed_not_after.tzinfo is None:
            raise ClaimSchemaError("observed_not_after must be timezone-aware")

        definition = self.registry.lookup(claim.predicate)
        if definition is None:
            return self._finish(
                claim,
                context,
                CheckerOutcome(SupportBits(), reason_code="UNREGISTERED_PREDICATE"),
                selected_refs=(),
            )

        # 1) Object / Args Schema. Malformed input is an upstream contract
        # error, rather than uncertainty about a real network condition.
        try:
            obj = definition.object_schema.model_validate(claim.object_data)
            args = definition.args_schema.model_validate(claim.args_data)
        except ValidationError as exc:
            raise ClaimSchemaError(str(exc)) from exc

        # 2) Predicate Registry + Checker Capability.
        support = definition.capability.supports(obj, args, context)
        if not support.supported:
            return self._finish(
                claim,
                context,
                CheckerOutcome(
                    SupportBits(),
                    reason_code=support.reason_code or "UNSUPPORTED_SEMANTICS",
                    detail=support.detail,
                ),
                selected_refs=(),
            )

        # 3) Evidence Requirement Resolver (pure: no device access).
        requirements = self.resolver.resolve(claim.predicate, obj, args, context)

        # 4) Evidence Ledger: select an applicable *snapshot-consistent* bundle.
        # Its adapter must enforce case id, epoch, parser/model versions,
        # observation time, source trust, coverage and ambiguous conflicts.
        selection = self.ledger.select(requirements, context)
        if selection.status is not SelectionStatus.READY:
            return self._finish(
                claim,
                context,
                CheckerOutcome(
                    SupportBits(),
                    reason_code=selection.reason_code or f"EVIDENCE_{selection.status.value}",
                    detail=selection.detail,
                    missing_facts=selection.missing_requirements,
                ),
                selected_refs=selection.selected_evidence_refs,
            )

        # 5) Predicate Checker: a deterministic, polarity-neutral calculation.
        result = definition.checker.check(obj, args, selection, context)
        illegal_refs = set(result.proof_evidence_refs) - set(selection.selected_evidence_refs)
        if illegal_refs:
            raise CheckerContractError(
                f"checker returned unselected evidence: {sorted(illegal_refs)}"
            )

        return self._finish(
            claim,
            context,
            result,
            selected_refs=selection.selected_evidence_refs,
        )

    def _finish(
        self,
        claim: AtomicClaim,
        context: EvaluationContext,
        outcome: CheckerOutcome,
        *,
        selected_refs: tuple[str, ...],
    ) -> ResultRef:
        truth = predicate_truth(outcome.bits)
        reason = outcome.reason_code
        if truth is TruthValue.UNKNOWN and reason is None:
            reason = (
                "CONFLICTING_SUPPORT"
                if outcome.bits.supports_true and outcome.bits.supports_false
                else "INSUFFICIENT_SUPPORT"
            )
        resolved_outcome = CheckerOutcome(
            bits=outcome.bits,
            proof_evidence_refs=tuple(sorted(set(outcome.proof_evidence_refs))),
            reason_code=reason,
            detail=outcome.detail,
            missing_facts=tuple(sorted(set(outcome.missing_facts))),
            trace=outcome.trace,
        )
        finding = VerificationFinding(
            finding_id=stable_finding_id(claim, context, resolved_outcome, selected_refs),
            claim_id=claim.claim_id,
            case_id=claim.case_id,
            predicate=claim.predicate,
            polarity=claim.polarity,
            predicate_truth=truth,
            assertion_truth=apply_polarity(truth, claim.polarity),
            support_bits=outcome.bits,
            selected_evidence_refs=tuple(sorted(set(selected_refs))),
            proof_evidence_refs=resolved_outcome.proof_evidence_refs,
            missing_facts=resolved_outcome.missing_facts,
            reason_code=resolved_outcome.reason_code,
            detail=resolved_outcome.detail,
            trace=resolved_outcome.trace,
            checker_model_version=context.checker_model_version,
            config_epoch=context.config_epoch,
            state_epoch=context.state_epoch,
            observed_not_after=context.observed_not_after,
            evaluated_at=datetime.now(UTC),
        )
        # Store failures propagate; they are infrastructure errors, not UNKNOWN.
        return self.store.put_if_absent(finding)


# The following are lightweight helpers for tests/demos only. In anthill,
# inject the real Predicate Registry and append-only FindingStore.
class MemoryRegistry:
    def __init__(self, definitions: tuple[PredicateDefinition, ...]):
        self._definitions = {item.name: item for item in definitions}

    def lookup(self, predicate: str) -> PredicateDefinition | None:
        return self._definitions.get(predicate)


class MemoryFindingStore:
    def __init__(self):
        self.findings: dict[str, VerificationFinding] = {}

    def put_if_absent(self, finding: VerificationFinding) -> ResultRef:
        self.findings.setdefault(finding.finding_id, finding)
        return ResultRef(finding_id=finding.finding_id)
