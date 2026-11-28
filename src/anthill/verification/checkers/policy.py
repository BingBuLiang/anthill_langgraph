"""Bounded FRR IPv4 BGP import route-map evaluation over normalized evidence."""

import json
from dataclasses import dataclass
from ipaddress import IPv4Network
from typing import Literal

from pydantic import Field, StrictBool, TypeAdapter, ValidationError, model_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    TruthValue,
)
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import (
    assess_applicability_detail,
    config_facts_can_be_combined,
    config_snapshot_applies,
)
from anthill.network.capabilities import CONFIG_SEMANTIC_MODEL_VERSION, READ_DEVICE_CONFIG
from anthill.network.config_slicer import (
    POLICY_NORMALIZER_ID,
    POLICY_NORMALIZER_VERSION,
)
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import CheckerOutcome, EvidenceBundle
from anthill.verification.objects import IdentityName
from anthill.verification.semantics import SemanticModelDescriptor, SemanticsProfile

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
    """One closed config snapshot assembled from per-object EXPLICIT_CONFIG evidence.

    A producer must preserve unsupported commands as explicit errors or in
    unsupported_features, including commands on rules that may not be reached.

    **能力状态（Step 2-c / P0 之后）**

    `PolicySnapshot` 是**消费侧装配产物**，不再是某个生产者直接落库的单条记录：
    `network/config_slicer.py` 把一次 `READ_DEVICE_CONFIG` 观测切成逐对象的
    `EXPLICIT_CONFIG` 事实（route-map 条目 / prefix-list），`check_policy_evaluates_to`
    用 `config_facts_can_be_combined` 把同一次同摘要观测里的片段组合成这里的闭包。
    归一化器身份由 Slicer 常量（`POLICY_NORMALIZER_ID` / `_VERSION`）声明，
    Profile 只允许经外部一致性测试认证的版本（YAML 本身不能提升信任）。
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
class PolicyCheckResult(CheckerOutcome):
    actual_action: PolicyAction | None = None
    matched_sequence: int | None = None

    @property
    def evidence_refs(self) -> tuple[str, ...]:
        return self.positive_evidence_refs + self.negative_evidence_refs


@dataclass(frozen=True, slots=True)
class _ConfigAssembly:
    r"""一次策略闭包装配的中间结果：要么产出快照，要么给出拒绝原因。"""

    snapshot: PolicySnapshot | None = None
    evidence_refs: tuple[str, ...] = ()
    reject: tuple[str, str] | None = None
    missing_facts: tuple[str, ...] = ()


def check_policy_evaluates_to(
    scope: PolicyScope,
    args: PolicyEvaluatesToArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    profile: SemanticsProfile,
) -> PolicyCheckResult:
    """Evaluate a policy for a supplied prefix. Peer binding and receipt are separate claims."""
    assembly = prepare_policy_proof(scope, args, evidence, evaluation, profile=profile)
    if assembly.reject is not None:
        return _unknown(*assembly.reject, assembly.missing_facts)
    assert assembly.snapshot is not None
    snapshot = assembly.snapshot
    refs = assembly.evidence_refs
    prefix = _PREFIX.validate_python(args.input_prefix)
    assert isinstance(prefix, IPv4Network)  # checked by the shared proof preparation
    action, sequence = _evaluate(snapshot, prefix)
    truth = (
        TruthValue.TRUE
        if args.expected_action is None or action == args.expected_action
        else TruthValue.FALSE
    )
    return PolicyCheckResult(
        predicate_truth=truth,
        actual_action=action,
        matched_sequence=sequence,
        positive_evidence_refs=refs if truth is TruthValue.TRUE else (),
        negative_evidence_refs=refs if truth is TruthValue.FALSE else (),
    )


def prepare_policy_proof(
    scope: PolicyScope,
    args: PolicyEvaluatesToArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    profile: SemanticsProfile,
) -> _ConfigAssembly:
    """Validate a closure independently of its route-map decision."""
    prefix = _PREFIX.validate_python(args.input_prefix)
    if (
        profile.platform != "frr"
        or not FRR_PREFIX_MODEL.accepts(profile)
        or scope.afi_safi not in profile.scope.afi_safi
        or scope.stage not in profile.scope.stages
        or not isinstance(prefix, IPv4Network)
        or evaluation.checker_model_version != profile.implementation.model_version
        or evaluation.semantic_model_version not in (None, CONFIG_SEMANTIC_MODEL_VERSION)
    ):
        return _rejected(
            "UNSUPPORTED_SEMANTICS", "Only the bounded IPv4 FRR BGP import model is supported."
        )

    if evaluation.semantics_profile_id is None or evaluation.semantics_profile_digest is None:
        return _rejected("PROFILE_PIN_MISSING", "EvaluationContext needs a profile ID and digest.")
    if (
        evaluation.semantics_profile_id != profile.profile_id
        or evaluation.semantics_profile_digest != profile.digest
    ):
        return _rejected("PROFILE_PIN_MISMATCH", "EvaluationContext pins a different profile.")

    assembly = _assemble_config_snapshot(
        evidence.records,
        scope=scope,
        args=args,
        profile=profile,
        evaluation=evaluation,
        case_id=evidence.case_id,
    )
    if assembly.reject is not None:
        return assembly
    assert assembly.snapshot is not None
    snapshot = assembly.snapshot

    if (
        snapshot.platform != profile.platform
        or snapshot.platform_version not in profile.platform_versions
    ):
        return _rejected(
            "UNSUPPORTED_SEMANTICS",
            f"Unsupported platform version: {snapshot.platform} {snapshot.platform_version}.",
        )
    if (
        snapshot.profile_id != profile.profile_id
        or snapshot.profile_digest != profile.digest
        or snapshot.normalizer_id != profile.parser.normalizer_id
        or snapshot.normalizer_version not in profile.parser.normalizer_versions
    ):
        return _rejected(
            "PROFILE_PROVENANCE_MISMATCH", "Snapshot producer/profile provenance is not approved."
        )
    if not snapshot.normalization_complete:
        return _rejected(
            "INCOMPLETE_POLICY_SNAPSHOT", "Policy closure was not confirmed by the normalizer."
        )
    if snapshot.unsupported_features:
        return _rejected(
            "UNSUPPORTED_SEMANTICS",
            f"Unsupported policy clauses: {', '.join(snapshot.unsupported_features)}.",
        )

    references = {entry.match.name for entry in snapshot.entries if entry.match is not None}
    missing = tuple(sorted(name for name in references if not snapshot.prefix_lists.get(name)))
    if missing:
        return _rejected(
            "MISSING_PREFIX_LIST",
            "Referenced prefix-list evidence is missing.",
            tuple(f"prefix-list:{name}" for name in missing),
        )
    if any(
        entry.prefix.version != 4 for name in references for entry in snapshot.prefix_lists[name]
    ):
        return _rejected("UNSUPPORTED_SEMANTICS", "A referenced prefix-list is not IPv4.")

    return assembly


def _rejected(code: str, reason: str, missing_facts: tuple[str, ...] = ()) -> _ConfigAssembly:
    return _ConfigAssembly(reject=(code, reason), missing_facts=missing_facts)




#: route-map 序列事实里可识别的键（与 `network/config_slicer.py` 输出对齐）。
_ROUTE_MAP_SEQUENCE_KEYS: frozenset[str] = frozenset(
    {
        "kind",
        "device",
        "route_map",
        "sequence",
        "policy_sequences",
        "action",
        "match",
        "vrf",
        "afi_safi",
        "stage",
        "normalization_complete",
        "unsupported_features",
        "platform_version",
    }
)
#: prefix-list 事实里可识别的顶层键。
_PREFIX_LIST_KEYS: frozenset[str] = frozenset(
    {
        "kind",
        "device",
        "name",
        "afi_safi",
        "entries",
        "normalization_complete",
        "unsupported_features",
        "platform_version",
    }
)




def policy_config_fragment_applies(
    record: EvidenceRecord,
    *,
    case_id: str,
    subject_key: str,
    evaluation: EvaluationContext,
) -> bool:
    """Admit fragments from the registered FRR slicer and the requested config snapshot."""
    return (
        record.case_id == case_id
        and record.subject_key == subject_key
        and record.origin is EvidenceOrigin.EXPLICIT_CONFIG
        and record.capability == READ_DEVICE_CONFIG
        and record.source_config_digest is not None
        and record.source_span is not None
        and record.coverage.completeness is CoverageCompleteness.COMPLETE
        and config_snapshot_applies(
            record, evaluation, semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION
        )
    )


def _config_fragment_eligible(
    record: EvidenceRecord,
    *,
    case_id: str,
    subject_key: str,
    profile: SemanticsProfile,
    evaluation: EvaluationContext,
) -> bool:
    return policy_fragment_reason(
        record, case_id=case_id, subject_key=subject_key, profile=profile, evaluation=evaluation,
    ) is None


def policy_fragment_reason(
    record: EvidenceRecord,
    *,
    case_id: str,
    subject_key: str,
    profile: SemanticsProfile,
    evaluation: EvaluationContext,
) -> str | None:
    config_evaluation = evaluation.model_copy(
        update={"semantic_model_version": CONFIG_SEMANTIC_MODEL_VERSION}
    )
    _, reason = assess_applicability_detail(
        record, config_evaluation, case_id=case_id, subject_key=subject_key, config_only=True,
    )
    if reason is not None:
        return reason
    if record.parser_version not in profile.parser.parser_versions:
        return "APPLICABILITY.PARSER_UNSUPPORTED"
    if (
        record.origin is not EvidenceOrigin.EXPLICIT_CONFIG
        or record.capability != READ_DEVICE_CONFIG
    ):
        return "CHECKER.ORIGIN_NOT_SUPPORTED"
    if record.coverage.completeness is not CoverageCompleteness.COMPLETE:
        return "CHECKER.COVERAGE_INSUFFICIENT"
    if record.source_span is None or record.source_config_digest is None:
        return "CHECKER.LOCAL_CLOSURE_INCOMPLETE"
    if record.source_span.view not in profile.parser.config_views:
        return "CHECKER.PROFILE_MISMATCH"
    return None


def policy_candidates(
    records: tuple[EvidenceRecord, ...], scope: PolicyScope, args: PolicyEvaluatesToArgs,
) -> tuple[EvidenceRecord, ...]:
    domain = scope.subject_key(args.policy_name)
    relevant = {domain}
    for record in records:
        if record.subject_key == domain:
            match = record.fact.get("match")
            if isinstance(match, dict) and match.get("kind") == "PREFIX_LIST_REF":
                name = match.get("name")
                if isinstance(name, str):
                    relevant.add(
                        json.dumps(["PREFIX_LIST", scope.device, name], separators=(",", ":"))
                    )
    return tuple(record for record in records if record.subject_key in relevant)


def policy_sequences_complete(records: list[EvidenceRecord]) -> bool:
    """Check the slicer's per-policy inventory against the selected snapshot fragments."""
    sequences = [record.fact.get("sequence") for record in records]
    if not sequences or any(type(sequence) is not int for sequence in sequences):
        return False
    expected = sorted(int(sequence) for sequence in sequences if isinstance(sequence, int))
    return all(
        isinstance(inventory := record.fact.get("policy_sequences"), list)
        and all(type(sequence) is int for sequence in inventory)
        and inventory == expected
        for record in records
    )


def _same_config_snapshot(left: EvidenceRecord, right: EvidenceRecord) -> bool:
    return (
        config_facts_can_be_combined(left, right)
        and left.parser_version == right.parser_version
        and left.version == right.version
        and left.source_span is not None
        and right.source_span is not None
        and left.source_span.view == right.source_span.view
        and left.source_span.section == right.source_span.section
    )


def _assemble_config_snapshot(
    records: tuple[EvidenceRecord, ...],
    *,
    scope: PolicyScope,
    args: PolicyEvaluatesToArgs,
    profile: SemanticsProfile,
    evaluation: EvaluationContext,
    case_id: str,
) -> _ConfigAssembly:
    r"""把逐对象 EXPLICIT_CONFIG 记录装配成单个 `PolicySnapshot`（Step 2-c / P0）。

    **组合判据（P0-4）**

    1. route-map 序列记录按主体键 `scope.subject_key(args.policy_name)` 选取；
       缺失时 `MISSING_POLICY_SNAPSHOT`。
    2. 全部片段必须 `config_facts_can_be_combined`（同 Case / 同 Observation /
       同非空 `source_config_digest`）；跨越多个快照的满足候选 → `AMBIGUOUS`。
    3. 引用到的 prefix-list（`match → PREFIX_LIST` 域）必须在同一快照里取到，
       否则 `MISSING_PREFIX_LIST`（"部分读取满足部分证据 ≠ 满足全部需求"）。
    4. 任一受影响片段带未识别子句（`unsupported_features` 或未知键）→ 整体
       `UNSUPPORTED_SEMANTICS`；**绝不静默忽略后给出决定**。
    5. 归一化器身份来自 Slicer 常量，平台/版本由 Profile 认证；均不参与本装配裁决。
    """
    domain = scope.subject_key(args.policy_name)

    seq_candidates = [
        record
        for record in records
        if _config_fragment_eligible(
            record,
            case_id=case_id,
            subject_key=domain,
            profile=profile,
            evaluation=evaluation,
        )
        and record.fact.get("kind") == "route_map_sequence"
    ]
    if not seq_candidates:
        return _ConfigAssembly(
            reject=(
                "MISSING_POLICY_SNAPSHOT",
                "No applicable route-map sequence evidence for the policy closure.",
            )
        )

    # 分组：同一 (Observation, digest) 才是同一份 Snapshot。
    groups: dict[tuple[str, str], list[EvidenceRecord]] = {}
    for record in seq_candidates:
        digest = record.source_config_digest
        if digest is None:
            continue
        groups.setdefault((record.observation_id, digest), []).append(record)
    if not groups:
        return _ConfigAssembly(
            reject=(
                "MISSING_POLICY_SNAPSHOT",
                "Policy fragments lack a shared config digest.",
            )
        )
    if len(groups) > 1:
        return _ConfigAssembly(
            reject=(
                "AMBIGUOUS_POLICY_SNAPSHOT",
                "Applicable policy fragments span multiple distinct snapshots.",
            )
        )
    (_, group_digest), seq_records = next(iter(groups.items()))
    if any(not _same_config_snapshot(seq_records[0], record) for record in seq_records):
        # 分组键已保证一致；此分支仅为防御。
        return _ConfigAssembly(
            reject=("AMBIGUOUS_POLICY_SNAPSHOT", "Policy fragments disagree on config digest.")
        )

    # 闭口标记：有候选但闭包未确认 → INCOMPLETE，而不是“没有证据”。
    closed_records = [
        record
        for record in seq_records
        if record.fact.get("normalization_complete") is True
    ]
    if len(closed_records) != len(seq_records):
        return _ConfigAssembly(
            reject=(
                "INCOMPLETE_POLICY_SNAPSHOT",
                "Policy closure was not confirmed by the normalizer.",
            )
        )
    seq_records = closed_records

    # 逐片段严格校验可识别键 + 结构化映射（未知键 → UNSUPPORTED，绝不静默忽略）。
    platform_versions: set[object] = set()
    unsupported: list[str] = []
    expected_identity = {
        "device": scope.device, "route_map": args.policy_name, "vrf": scope.vrf,
        "afi_safi": scope.afi_safi, "stage": scope.stage,
    }
    for record in seq_records:
        fact = record.fact
        if any(fact.get(field) != value for field, value in expected_identity.items()):
            return _ConfigAssembly(
                reject=("UNSUPPORTED_SEMANTICS", "Route-map evidence disagrees with its scope.")
            )
        unknown = set(fact) - _ROUTE_MAP_SEQUENCE_KEYS
        if unknown:
            return _ConfigAssembly(
                reject=(
                    "UNSUPPORTED_SEMANTICS",
                    f"Unsupported policy fields: {', '.join(sorted(unknown))}.",
                )
            )
        features = fact.get("unsupported_features")
        if not isinstance(features, list) or any(not isinstance(item, str) for item in features):
            return _ConfigAssembly(
                reject=("UNSUPPORTED_SEMANTICS", "Missing or invalid route-map feature provenance.")
            )
        unsupported.extend(item for item in features if isinstance(item, str))
        version = fact.get("platform_version")
        platform_versions.add(version if isinstance(version, str) else None)
    if len(platform_versions) > 1:
        return _ConfigAssembly(
            reject=("UNSUPPORTED_SEMANTICS", "Policy fragments disagree on platform version.")
        )
    platform_version = next(iter(platform_versions))
    if not isinstance(platform_version, str) or platform_version not in profile.platform_versions:
        return _ConfigAssembly(
            reject=("UNSUPPORTED_SEMANTICS", "The config does not attest an approved FRR version.")
        )

    try:
        entries = [
            RouteMapEntry(
                sequence=fact["sequence"],
                action=fact["action"],
                match=fact["match"],
            )
            for fact in sorted(
                (record.fact for record in seq_records),
                key=lambda fact: fact["sequence"],
            )
        ]
        _ = PolicySnapshot(**{
            "platform": profile.platform,
            "platform_version": platform_version,
            "normalization_complete": True,
            "source_config_digest": group_digest,
            "normalizer_id": POLICY_NORMALIZER_ID,
            "normalizer_version": POLICY_NORMALIZER_VERSION,
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "entries": entries,
            "prefix_lists": {},
            "unsupported_features": unsupported,
        })
    except (KeyError, TypeError, ValidationError, ValueError) as exc:
        if isinstance(exc, ValidationError):
            detail = ", ".join(
                ".".join(map(str, error["loc"])) or "entry" for error in exc.errors()
            )
        else:
            detail = str(exc)
        return _ConfigAssembly(
            reject=(
                "UNSUPPORTED_SEMANTICS",
                f"Unsupported or invalid policy fields: {detail}.",
            )
        )

    if not policy_sequences_complete(seq_records):
        return _ConfigAssembly(
            reject=(
                "INCOMPLETE_POLICY_SNAPSHOT",
                "Route-map sequences do not match the observed inventory.",
            )
        )

    # 引用到的 prefix-list 必须在同一份 Snapshot 里取到。
    references = {entry.match.name for entry in entries if entry.match is not None}
    prefix_lists: dict[str, list[PrefixListEntry]] = {}
    used = {record.evidence_id for record in seq_records}
    for name in references:
        pl_key = json.dumps(["PREFIX_LIST", scope.device, name], separators=(",", ":"))
        pl_records = [
            record
            for record in records
            if _config_fragment_eligible(
                record,
                case_id=case_id,
                subject_key=pl_key,
                profile=profile,
                evaluation=evaluation,
            )
            and record.fact.get("kind") == "prefix_list"
            and record.fact.get("name") == name
            and record.fact.get("device") == scope.device
            and record.fact.get("afi_safi") == "ipv4"
            and record.fact.get("normalization_complete") is True
            and record.fact.get("platform_version") == platform_version
            and _same_config_snapshot(seq_records[0], record)
        ]
        if not pl_records:
            return _ConfigAssembly(
                reject=(
                    "MISSING_PREFIX_LIST",
                    "Referenced prefix-list evidence is missing.",
                ),
                missing_facts=(f"prefix-list:{name}",),
            )
        prefix_entries: list[PrefixListEntry] = []
        for record in pl_records:
            used.add(record.evidence_id)
            unknown = set(record.fact) - _PREFIX_LIST_KEYS
            if unknown:
                return _ConfigAssembly(
                    reject=(
                        "UNSUPPORTED_SEMANTICS",
                        f"Unsupported prefix-list fields: {', '.join(sorted(unknown))}.",
                    )
                )
            features = record.fact.get("unsupported_features")
            if not isinstance(features, list) or any(
                not isinstance(item, str) for item in features
            ):
                return _ConfigAssembly(
                    reject=("UNSUPPORTED_SEMANTICS", "Missing or invalid prefix-list provenance.")
                )
            unsupported.extend(item for item in features if isinstance(item, str))
            try:
                for entry in record.fact.get("entries", ()):
                    prefix_entries.append(PrefixListEntry(**entry))
            except (TypeError, ValidationError, ValueError) as exc:
                if isinstance(exc, ValidationError):
                    detail = ", ".join(
                        ".".join(map(str, error["loc"])) or "entry" for error in exc.errors()
                    )
                else:
                    detail = str(exc)
                return _ConfigAssembly(
                    reject=(
                        "UNSUPPORTED_SEMANTICS",
                        f"Unsupported or invalid prefix-list entries: {detail}.",
                    )
                )
        prefix_lists[name] = prefix_entries

    snapshot = PolicySnapshot(
        platform=profile.platform,
        platform_version=platform_version,
        normalization_complete=True,
        source_config_digest=group_digest,
        normalizer_id=POLICY_NORMALIZER_ID,
        normalizer_version=POLICY_NORMALIZER_VERSION,
        profile_id=profile.profile_id,
        profile_digest=profile.digest,
        entries=entries,
        prefix_lists=prefix_lists,
        unsupported_features=unsupported,
    )
    return _ConfigAssembly(snapshot=snapshot, evidence_refs=tuple(sorted(used)))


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
        reason_code=code,
        unresolved_reason=reason,
        missing_facts=missing_facts,
    )
