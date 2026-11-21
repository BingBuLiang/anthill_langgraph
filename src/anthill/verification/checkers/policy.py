"""Bounded FRR IPv4 BGP import route-map evaluation over normalized evidence."""

import json
from dataclasses import dataclass
from ipaddress import IPv4Network
from typing import Literal

from pydantic import Field, StrictBool, TypeAdapter, ValidationError, model_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.enums import AssertionPolarity, EvidenceOrigin, TruthValue
from anthill.contracts.evidence import EvaluationContext
from anthill.evidence.applicability import EvidenceApplicability, assess_applicability
from anthill.evidence.coverage import can_prove_absence
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.objects import IdentityName
from anthill.verification.semantics import SemanticModelDescriptor, SemanticsProfile
from anthill.verification.truth import assertion_truth

POLICY_MODEL_VERSION = "frr-route-map-prefix-v1"

# The code-side evaluator contract cannot be expanded by editing YAML.
# A new IR feature requires an implementation + conformance tests first.
FRR_PREFIX_MODEL = SemanticModelDescriptor(
    model_version=POLICY_MODEL_VERSION,
    evaluator_id="frr.route-map-prefix-exact.v1",
    ir_schema="route-map-prefix-exact.v1",
    supported_features=frozenset(
        {
            "route_map.ordered_entries",
            "route_map.permit_deny",
            "route_map.match_none",
            "route_map.match_prefix_list_exact",
            "prefix_list.ordered_entries",
            "prefix_list.permit_deny",
            "route_map.implicit_deny",
            "route_map.closed_references",
        }
    ),
    default_action="DENY",
    predicates=frozenset({"POLICY_EVALUATES_TO"}),
    afi_safi=frozenset({"ipv4"}),
    stages=frozenset({"bgp_import"}),
)
_PREFIX = TypeAdapter(RoutePrefix)

type PolicyAction = Literal["PERMIT", "DENY"]


class PolicyScope(StrictModel):
    device: IdentityName
    vrf: IdentityName
    afi_safi: IdentityName
    stage: IdentityName

    def subject_key(self, policy_name: str) -> str:
        parts = ["ROUTING_POLICY", self.device, self.vrf, self.afi_safi, self.stage, policy_name]
        return json.dumps(parts, separators=(",", ":"))


class PrefixListEntry(StrictModel):
    sequence: int = Field(strict=True, gt=0)
    action: PolicyAction
    prefix: RoutePrefix


class PrefixListMatch(StrictModel):
    # Normalized semantic IR token, not a vendor CLI command.
    kind: Literal["PREFIX_LIST_REF"]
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

    **能力状态（T01 标注）：契约完整，生产者尚未接线。**

    本类是“已归一化的完整策略配置”的**消费侧契约**，不是生产者。当前仓库里
    没有任何可信归一化器会生成它所需的 `fact`，具体缺口：

    1. **没有 `EXPLICIT_CONFIG` 证据生产者**：`check_policy_evaluates_to()`
       只从 `record.origin is EvidenceOrigin.EXPLICIT_CONFIG` 且
       `can_prove_absence(...)` 的证据里挑候选；现有 Gateway 只产出运行状态
       （Rib/Fib/Neighbor），读配置的能力属于 **T13**。
    2. **没有路由策略依赖关系生产者**：`ROUTE_MAP_BOUND_TO_PEER` 之类的
       `NetworkRelation` 目前无人发布，属于 **T14**。
    3. **没有 Profile 装配**：`profile` 由 Runtime 选定并在
       `EvaluationContext` 上 pin，但 Host 当前传空 profile 表（**T11**）；
       缺注入时 `_policy` 直接返回 `SEMANTIC_PROFILE_UNCONFIRMED`。

    因此：**`PolicySnapshot` 存在不代表政策判定可用**。在上述三项完成前，
    `POLICY_EVALUATES_TO` 在真实运行中只会得到 `UNKNOWN`。
    """

    platform: IdentityName
    platform_version: IdentityName
    # Trusted normalizer must attest complete traversal of the active policy
    # and all transitive references; YAML cannot certify this by itself.
    normalization_complete: StrictBool
    # Hash of the full active configuration artifact; the trusted ingestion
    # path must verify it against the Observation stored in the Ledger.
    source_config_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    normalizer_id: IdentityName
    normalizer_version: IdentityName
    profile_id: IdentityName
    profile_digest: str
    entries: list[RouteMapEntry] = Field(min_length=1)
    prefix_lists: dict[IdentityName, list[PrefixListEntry]]
    # Required; an absent field is NOT evidence that all semantics were known.
    unsupported_features: list[str]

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
    profile: SemanticsProfile,
    polarity: AssertionPolarity = AssertionPolarity.POSITIVE,
) -> PolicyCheckResult:
    """Evaluate a policy for a supplied prefix. Peer binding and receipt are separate claims."""
    prefix = _PREFIX.validate_python(args.input_prefix)
    if (
        not FRR_PREFIX_MODEL.accepts(profile)
        or scope.afi_safi not in profile.scope.afi_safi
        or scope.stage not in profile.scope.stages
        or not isinstance(prefix, IPv4Network)
        or evaluation.checker_model_version != profile.implementation.model_version
    ):
        return _unknown(
            "UNSUPPORTED_SEMANTICS", "Only the bounded IPv4 FRR BGP import model is supported."
        )

    # # A Profile is selected and pinned by Runtime before Checker execution.
    # if (
    #     evaluation.semantics_profile_id != profile.profile_id
    #     or evaluation.semantics_profile_digest != profile.digest
    # ):
    #     return _unknown(
    #         "PROFILE_PIN_MISMATCH", "EvaluationContext does not pin the supplied profile."
    #     )

    domain = scope.subject_key(args.policy_name)
    candidates = [
        record
        for record in evidence.records
        if record.origin is EvidenceOrigin.EXPLICIT_CONFIG
        and record.parser_version in profile.parser.parser_versions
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
    if (
        snapshot.platform != profile.platform
        or snapshot.platform_version not in profile.platform_versions
    ):
        return _unknown(
            "UNSUPPORTED_SEMANTICS",
            f"Unsupported platform version: {snapshot.platform} {snapshot.platform_version}.",
        )
    if (
        snapshot.profile_id != profile.profile_id
        or snapshot.profile_digest != profile.digest
        or snapshot.normalizer_id != profile.parser.normalizer_id
        or snapshot.normalizer_version not in profile.parser.normalizer_versions
    ):
        return _unknown(
            "PROFILE_PROVENANCE_MISMATCH", "Snapshot producer/profile provenance is not approved."
        )
    if not snapshot.normalization_complete:
        return _unknown(
            "INCOMPLETE_POLICY_SNAPSHOT", "Policy closure was not confirmed by the normalizer."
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
