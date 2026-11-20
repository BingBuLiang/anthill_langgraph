"""Bounded FRR IPv4 BGP import route-map evaluation over normalized evidence."""

import json
from collections.abc import Set
from dataclasses import dataclass
from ipaddress import IPv4Network
from typing import Literal

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.enums import AssertionPolarity, EvidenceOrigin, TruthValue
from anthill.contracts.evidence import EvaluationContext
from anthill.evidence.applicability import EvidenceApplicability, assess_applicability
from anthill.evidence.coverage import can_prove_absence
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.objects import IdentityName
from anthill.verification.truth import assertion_truth

POLICY_MODEL_VERSION = "frr-route-map-prefix-v1"
_PREFIX = TypeAdapter(RoutePrefix)

type PolicyAction = Literal["PERMIT", "DENY"]


class PolicyScope(StrictModel):
    device: IdentityName
    vrf: IdentityName
    afi_safi: IdentityName
    stage: IdentityName

    def subject_key(self, policy_name: str) -> str:
        parts = ["ROUTE_MAP", self.device, self.vrf, self.afi_safi, self.stage, policy_name]
        return json.dumps(parts, separators=(",", ":"))


class PrefixListEntry(StrictModel):
    sequence: int = Field(strict=True, gt=0)
    action: PolicyAction
    prefix: RoutePrefix


class PrefixListMatch(StrictModel):
    kind: Literal["match ip address prefix-list"]
    name: IdentityName


class RouteMapEntry(StrictModel):
    sequence: int = Field(strict=True, gt=0)
    action: PolicyAction
    # Null explicitly represents a rule with no match conditions.
    match: PrefixListMatch | None


class PolicySnapshot(StrictModel):
    """One closed config snapshot from a trusted normalizer.

    A producer must preserve unsupported commands as explicit errors or in
    unsupported_features, including commands on rules that may not be reached.
    """

    platform: IdentityName
    platform_version: IdentityName
    entries: list[RouteMapEntry] = Field(min_length=1)
    prefix_lists: dict[IdentityName, list[PrefixListEntry]]
    unsupported_features: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_sequences(self) -> "PolicySnapshot":
        if len({entry.sequence for entry in self.entries}) != len(self.entries):
            raise ValueError("duplicate route-map sequence")
        for name, entries in self.prefix_lists.items():
            if len({entry.sequence for entry in entries}) != len(entries):
                raise ValueError(f"duplicate prefix-list sequence: {name}")
        return self


@dataclass(frozen=True, slots=True)
class PolicyCheckResult:
    predicate_truth: TruthValue
    assertion_truth: TruthValue
    actual_action: PolicyAction | None = None
    matched_sequence: int | None = None
    evidence_refs: tuple[str, ...] = ()
    reason_code: str | None = None
    unresolved_reason: str | None = None
    missing_facts: tuple[str, ...] = ()


def check_policy_evaluates_to(
    scope: PolicyScope,
    args: PolicyEvaluatesToArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
    approved_frr_versions: Set[str],
    polarity: AssertionPolarity = AssertionPolarity.POSITIVE,
) -> PolicyCheckResult:
    """Evaluate a policy for a supplied prefix. Peer binding and receipt are separate claims."""
    prefix = _PREFIX.validate_python(args.input_prefix)
    if (
        scope.afi_safi != "ipv4"
        or scope.stage != "bgp_import"
        or not isinstance(prefix, IPv4Network)
        or evaluation.checker_model_version != POLICY_MODEL_VERSION
    ):
        return _unknown(
            "UNSUPPORTED_SEMANTICS", "Only the bounded IPv4 FRR BGP import model is supported."
        )

    domain = scope.subject_key(args.policy_name)
    candidates = [
        record
        for record in evidence.records
        if record.origin is EvidenceOrigin.EXPLICIT_CONFIG
        and record.parser_version in parser_versions
        and can_prove_absence(record.coverage, domain)
        and assess_applicability(record, evaluation, case_id=evidence.case_id, subject_key=domain)
        is EvidenceApplicability.APPLICABLE
    ]
    if not candidates:
        return _unknown("MISSING_POLICY_SNAPSHOT", "No applicable complete policy snapshot.")
    record = candidates[0]
    if any(candidate.fact != record.fact for candidate in candidates[1:]):
        return _unknown("AMBIGUOUS_POLICY_SNAPSHOT", "Applicable policy snapshots disagree.")

    try:
        snapshot = PolicySnapshot.model_validate(record.fact)
    except ValidationError as exc:
        locations = ", ".join(
            ".".join(map(str, error["loc"])) or "snapshot" for error in exc.errors()
        )
        return _unknown(
            "UNSUPPORTED_SEMANTICS", f"Unsupported or invalid policy fields: {locations}"
        )
    if snapshot.platform != "frr" or snapshot.platform_version not in approved_frr_versions:
        return _unknown(
            "UNSUPPORTED_SEMANTICS",
            f"Unsupported platform version: {snapshot.platform} {snapshot.platform_version}.",
        )
    if snapshot.unsupported_features:
        return _unknown(
            "UNSUPPORTED_SEMANTICS",
            f"Unsupported policy clauses: {', '.join(snapshot.unsupported_features)}.",
        )

    references = {entry.match.name for entry in snapshot.entries if entry.match is not None}
    missing = tuple(sorted(name for name in references if not snapshot.prefix_lists.get(name)))
    if missing:
        return _unknown(
            "MISSING_PREFIX_LIST",
            "Referenced prefix-list evidence is missing.",
            tuple(f"prefix-list:{name}" for name in missing),
        )
    if any(
        entry.prefix.version != 4 for name in references for entry in snapshot.prefix_lists[name]
    ):
        return _unknown("UNSUPPORTED_SEMANTICS", "A referenced prefix-list is not IPv4.")

    action, sequence = _evaluate(snapshot, prefix)
    truth = TruthValue.TRUE if action == args.expected_action else TruthValue.FALSE
    return PolicyCheckResult(
        predicate_truth=truth,
        assertion_truth=assertion_truth(truth, polarity),
        actual_action=action,
        matched_sequence=sequence,
        evidence_refs=tuple(sorted({candidate.evidence_id for candidate in candidates})),
    )


def _evaluate(snapshot: PolicySnapshot, prefix: IPv4Network) -> tuple[PolicyAction, int | None]:
    for entry in sorted(snapshot.entries, key=lambda rule: rule.sequence):
        if entry.match is None:
            return entry.action, entry.sequence
        rules = snapshot.prefix_lists[entry.match.name]
        match = next(
            (
                rule
                for rule in sorted(rules, key=lambda rule: rule.sequence)
                if rule.prefix == prefix
            ),
            None,
        )
        # A prefix-list deny skips this route-map entry.
        if match is not None and match.action == "PERMIT":
            return entry.action, entry.sequence
    return "DENY", None


def _unknown(code: str, reason: str, missing_facts: tuple[str, ...] = ()) -> PolicyCheckResult:
    return PolicyCheckResult(
        predicate_truth=TruthValue.UNKNOWN,
        assertion_truth=TruthValue.UNKNOWN,
        reason_code=code,
        unresolved_reason=reason,
        missing_facts=missing_facts,
    )
