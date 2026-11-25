"""Single-claim verification using the domain contracts and installed checkers."""

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from hashlib import sha256
from threading import Lock
from typing import Protocol

from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import TruthValue
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.evidence.applicability import EvidenceApplicability, assess_joint_applicability
from anthill.evidence.ledger import InMemoryEvidenceLedger, InvalidationKind
from anthill.network.capabilities import CONFIG_SEMANTIC_MODEL_VERSION
from anthill.network.config_slicer import POLICY_NORMALIZER_ID, POLICY_NORMALIZER_VERSION
from anthill.verification.args import (
    EqualsArgs,
    ExistsArgs,
    PolicyEvaluatesToArgs,
    PredicateArgs,
    RelationExistsArgs,
)
from anthill.verification.checkers.core import (
    CheckerOutcome,
    EvidenceBundle,
    check_equals,
    check_exists,
    check_single_record,
    single_record_support,
)
from anthill.verification.checkers.policy import (
    FRR_PREFIX_MODEL,
    PolicyCheckResult,
    PolicyScope,
    check_policy_evaluates_to,
    policy_candidates,
    policy_config_fragment_applies,
    policy_fragment_reason,
    prepare_policy_proof,
)
from anthill.verification.objects import (
    BgpPeerIdentity,
    BgpRouteIdentity,
    ObjectIdentity,
    RoutingPolicyIdentity,
    default_route_query_semantics,
)
from anthill.verification.predicates import PredicateSpec
from anthill.verification.requirements import EvidenceRequirementPlan, EvidenceRequirementResolver
from anthill.verification.semantics import (
    ProfileResolution,
    SemanticsProfile,
    SemanticsProfileRegistry,
)
from anthill.verification.truth import assertion_truth, truth_from_support

type Checker = Callable[
    [
        ObjectIdentity,
        PredicateArgs,
        EvidenceBundle,
        EvaluationContext,
        frozenset[str],
        SemanticsProfile | None,
    ],
    CheckerOutcome,
]


class FindingStore(Protocol):
    def get(self, finding_id: str) -> VerificationFinding | None: ...

    def put_if_absent(self, finding: VerificationFinding) -> VerificationFinding: ...

    def replace(self, finding: VerificationFinding) -> VerificationFinding: ...


class MemoryFindingStore:
    def __init__(self) -> None:
        self._findings: dict[str, VerificationFinding] = {}
        self._lock = Lock()

    def put_if_absent(self, finding: VerificationFinding) -> VerificationFinding:
        with self._lock:
            saved = self._findings.get(finding.finding_id)
            if saved is not None and _decisive_content(saved) != _decisive_content(finding):
                raise ContractViolation(f"finding ID collision: {finding.finding_id}")
            stored = self._findings.setdefault(
                finding.finding_id, finding.model_copy(deep=True)
            )
            return stored.model_copy(deep=True)

    def replace(self, finding: VerificationFinding) -> VerificationFinding:
        r"""就地替换一条**已提交存在**的 Finding（P2-3 取证失败注解）。

        与 `put_if_absent` 不同，本方法是**更新**语义：仅用于把一条已入库的 UNKNOWN
        Finding 换成同一 `finding_id`、追加了 `unresolved_reason` 注解的副本。
        要求记录必须已存在（找不到就报契约错误，绝不静默新建），且 `finding_id`
        严格保持不变——注解不改变这条 Finding 的身份与真值，只补一句“为什么没拿到
        证据”的原因。

        **决定性内容不可变（Phase 3 §6.6）**：`finding_id` 的取值由 `unresolved_reason`
        之外的**决定性字段**内容寻址（见 `_decisive_content`），因此 `replace` 只允许
        更新**非决定性**字段（当前即 `unresolved_reason`）。任何试图通过本归口修改
        决定性的 claim/真值/证据引用/版本等内容的调用都会被拒绝——下层通用接口不能
        被用来绕过注解语义改写已入库的判定。
        """
        with self._lock:
            saved = self._findings.get(finding.finding_id)
            if saved is None:
                raise ContractViolation(
                    f"cannot replace missing finding: {finding.finding_id}"
                )
            if _decisive_content(saved) != _decisive_content(finding):
                raise ContractViolation(
                    f"replace must not alter decisive finding content: {finding.finding_id}"
                )
            self._findings[finding.finding_id] = finding.model_copy(deep=True)
            return finding.model_copy(deep=True)

    def get(self, finding_id: str) -> VerificationFinding | None:
        with self._lock:
            finding = self._findings.get(finding_id)
            return finding.model_copy(deep=True) if finding is not None else None

    def all(self) -> tuple[VerificationFinding, ...]:
        with self._lock:
            return tuple(finding.model_copy(deep=True) for finding in self._findings.values())


def _decisive_content(finding: VerificationFinding) -> dict[str, object]:
    r"""一条 Finding 的**决定性内容**（参与身份寻址，见运行时的身份哈希契约）。

    `finding_id = "vf-" + sha256([case_id, decisive])`，且 `unresolved_reason`
    不参与——它是人类可读的辅助原因，会被取证失败注解就地追加（P2-3/Phase 3）。
    因此“身份相同”只代表决定性内容相同；`unresolved_reason` 可以不同（如注解前后），
    不构成内容碰撞，也不得通过 `replace` 之外的路径修改（`replace` 也只允许改它）。

    本函数返回**与身份哈希完全一致**的 JSON 载荷（去掉 `case_id`，因为它已被
    编进 ID 自身），保证“ID 相同 ⇔ 决定性内容相同”这个契约在 store 比较路径上
    与运行时哈希路径逐字对齐。
    """
    content = finding.model_dump(mode="json", exclude={"finding_id", "unresolved_reason"})
    for optional_field in ("evidence_reasons", "policy_action", "policy_sequence"):
        if not content[optional_field]:
            content.pop(optional_field)
    if finding.checker_id is None and finding.reason_code is None:
        # Pre-P0 findings used the old shape when computing their persisted IDs.
        content.pop("checker_id")
        content.pop("reason_code")
        if (
            finding.evaluation.semantic_model_version is None
            and finding.evaluation.semantics_profile_id is None
            and finding.evaluation.semantics_profile_digest is None
        ):
            for field in (
                "semantic_model_version", "semantics_profile_id", "semantics_profile_digest",
            ):
                content["evaluation"].pop(field)
    return content


def _exists(
    subject: ObjectIdentity,
    args: PredicateArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    parsers: frozenset[str],
    _profile: SemanticsProfile | None,
) -> CheckerOutcome:
    if not isinstance(subject, BgpRouteIdentity) or not isinstance(args, ExistsArgs):
        raise ContractViolation("EXISTS checker received an incompatible subject or args")
    return check_exists(subject, args, evidence, evaluation, parser_versions=parsers)


def _equals(
    subject: ObjectIdentity,
    args: PredicateArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    parsers: frozenset[str],
    _profile: SemanticsProfile | None,
) -> CheckerOutcome:
    if not isinstance(subject, BgpPeerIdentity) or not isinstance(args, EqualsArgs):
        raise ContractViolation("EQUALS checker received an incompatible subject or args")
    return check_equals(subject, args, evidence, evaluation, parser_versions=parsers)


def _single_record(
    subject: ObjectIdentity,
    args: PredicateArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    parsers: frozenset[str],
    _profile: SemanticsProfile | None,
) -> CheckerOutcome:
    detail = (
        "No applicable explicit binding witness. Absence is not provable from this view."
        if isinstance(args, RelationExistsArgs)
        else "No applicable observation of the asserted attribute."
    )
    return check_single_record(
        evidence, evaluation,
        lambda record: single_record_support(
            record, subject, args, evaluation,
            case_id=evidence.case_id, parser_versions=parsers,
        ),
        detail,
    )


def _policy(
    subject: ObjectIdentity,
    args: PredicateArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    parsers: frozenset[str],
    profile: SemanticsProfile | None,
) -> CheckerOutcome:
    if not isinstance(subject, RoutingPolicyIdentity) or not isinstance(
        args, PolicyEvaluatesToArgs
    ):
        raise ContractViolation("policy checker received an incompatible subject or args")
    if profile is None:
        return CheckerOutcome(
            TruthValue.UNKNOWN,
            excluded_evidence_refs=tuple(sorted({item.evidence_id for item in evidence.records})),
            unresolved_reason="SEMANTIC_PROFILE_UNCONFIRMED",
        )
    outcome = check_policy_evaluates_to(
        PolicyScope(
            device=subject.device, vrf=subject.vrf, afi_safi=subject.afi_safi, stage=subject.stage
        ),
        args,
        EvidenceBundle(
            evidence.case_id,
            tuple(record for record in evidence.records if record.parser_version in parsers),
        ),
        evaluation,
        profile=profile,
    )
    reasons = {}
    for record in evidence.records:
        if record.evidence_id in outcome.evidence_refs:
            continue
        reason = (
            "APPLICABILITY.PARSER_UNSUPPORTED" if record.parser_version not in parsers
            else policy_fragment_reason(
                record, case_id=evidence.case_id, subject_key=record.subject_key,
                profile=profile, evaluation=evaluation,
            )
        )
        code = {
            "MISSING_PREFIX_LIST": "DEPENDENCY_MISSING",
            "MISSING_POLICY_SNAPSHOT": "LOCAL_CLOSURE_INCOMPLETE",
            "INCOMPLETE_POLICY_SNAPSHOT": "LOCAL_CLOSURE_INCOMPLETE",
            "AMBIGUOUS_POLICY_SNAPSHOT": "JOINT_COMPATIBILITY_CONFLICT",
            "UNSUPPORTED_SEMANTICS": "UNSUPPORTED_SEMANTIC_FEATURE",
        }.get(outcome.reason_code or "", "NON_DECISIVE_EVIDENCE")
        reasons[record.evidence_id] = reason or f"CHECKER.{code}"
    details = (outcome.reason_code, outcome.unresolved_reason)
    return replace(
        outcome, excluded_evidence_refs=tuple(sorted(reasons)), evidence_reasons=reasons,
        unresolved_reason=" - ".join(detail for detail in details if detail) or None,
    )


def _validate_outcome(
    outcome: CheckerOutcome,
    subject: ObjectIdentity,
    args: PredicateArgs,
    bundle: EvidenceBundle,
    evaluation: EvaluationContext,
    parsers: frozenset[str],
    profile: SemanticsProfile | None,
) -> None:
    """Check references and proof conditions without evaluating a policy's action again."""
    records = {record.evidence_id: record for record in bundle.records}
    positive = set(outcome.positive_evidence_refs)
    negative = set(outcome.negative_evidence_refs)
    excluded = set(outcome.excluded_evidence_refs)
    if (
        positive & negative or (positive | negative) & excluded
        or not (positive | negative | excluded) <= records.keys()
        or not outcome.evidence_reasons.keys() <= excluded
        or outcome.predicate_truth is not truth_from_support(bool(positive), bool(negative))
        or any(records[ref].case_id != bundle.case_id for ref in positive | negative)
    ):
        raise ContractViolation("checker returned an ungrounded result")
    if not (positive or negative):
        if isinstance(outcome, PolicyCheckResult) and (
            outcome.actual_action is not None or outcome.matched_sequence is not None
        ):
            raise ContractViolation("unknown policy result declares a decision")
        return
    if isinstance(subject, RoutingPolicyIdentity) and isinstance(args, PolicyEvaluatesToArgs):
        if profile is None or not isinstance(outcome, PolicyCheckResult):
            raise ContractViolation("checker returned an ungrounded policy result")
        scope = PolicyScope(
            device=subject.device, vrf=subject.vrf, afi_safi=subject.afi_safi, stage=subject.stage,
        )
        approved = EvidenceBundle(
            bundle.case_id,
            tuple(record for record in bundle.records if record.parser_version in parsers),
        )
        proof = prepare_policy_proof(scope, args, approved, evaluation, profile=profile)
        if (
            proof.snapshot is None
            or (positive | negative) != set(proof.evidence_refs)
            or outcome.actual_action not in ("PERMIT", "DENY")
            or bool(positive) != (outcome.actual_action == args.expected_action)
            or bool(negative) != (outcome.actual_action != args.expected_action)
            or (
                outcome.matched_sequence is None
                and outcome.actual_action != profile.implementation.default_action
            )
            or (
                outcome.matched_sequence is not None
                and not any(
                    entry.sequence == outcome.matched_sequence
                    and entry.action == outcome.actual_action
                    for entry in proof.snapshot.entries
                )
            )
        ):
            raise ContractViolation("checker returned an ungrounded policy result")
        return
    for refs, expected in ((positive, True), (negative, False)):
        for ref in refs:
            support, _ = single_record_support(
                records[ref], subject, args, evaluation,
                case_id=bundle.case_id, parser_versions=parsers,
            )
            if support is not expected:
                raise ContractViolation("checker returned evidence outside its proof conditions")
    if positive and negative and not all(
        assess_joint_applicability(records[left], records[right], evaluation=evaluation)
        is EvidenceApplicability.APPLICABLE
        for left in positive for right in negative
    ):
        raise ContractViolation("checker returned incomparable opposing proofs")



def resolve_policy_profile(
    registry: SemanticsProfileRegistry,
    spec: PredicateSpec,
    subject: RoutingPolicyIdentity,
    evaluation: EvaluationContext,
    records: tuple[EvidenceRecord, ...],
    *,
    case_id: str,
    parsers: frozenset[str],
) -> ProfileResolution:
    """Resolve against trusted, applicable FRR configuration evidence."""
    model = spec.semantic_model
    if (
        model is None
        or spec.checker_id != model.evaluator_id
        or subject.afi_safi not in model.afi_safi
        or subject.stage not in model.stages
        or evaluation.checker_model_version != model.model_version
        or evaluation.semantic_model_version not in (None, CONFIG_SEMANTIC_MODEL_VERSION)
    ):
        return ProfileResolution(None, "UNSUPPORTED_SEMANTICS", "No evaluator for this scope.")
    if (evaluation.semantics_profile_id is None) != (evaluation.semantics_profile_digest is None):
        return ProfileResolution(
            None, "PROFILE_PIN_MISSING", "Both profile ID and digest must be pinned."
        )
    if not registry.all_profiles():
        return ProfileResolution(
            None, "SEMANTIC_PROFILE_UNAVAILABLE", "No loaded profile registry entries."
        )

    inputs = {
        (record.fact.get("platform_version"), record.parser_version, record.source_span.view)
        for record in records
        if record.parser_version in parsers
        and record.source_span is not None
        and record.fact.get("kind") == "route_map_sequence"
        and policy_config_fragment_applies(
            record, case_id=case_id, subject_key=subject.domain, evaluation=evaluation
        )
        and isinstance(record.fact.get("platform_version"), str)
        and record.fact["platform_version"]
    }
    if not inputs:
        return ProfileResolution(
            None, "PLATFORM_VERSION_UNCONFIRMED",
            "No applicable FRR config attests the device version.",
        )
    if len(inputs) != 1:
        return ProfileResolution(
            None, "AMBIGUOUS_PLATFORM_SEMANTICS",
            "Applicable config records disagree on version, parser or view.",
        )
    ((version, parser, view),) = inputs
    assert isinstance(version, str)
    return registry.resolve(
        platform="frr",
        platform_version=version,
        parser_version=parser,
        predicate=spec.name.value,
        afi_safi=subject.afi_safi,
        stage=subject.stage,
        model_version=model.model_version,
        model=model,
        config_view=view,
        normalizer_id=POLICY_NORMALIZER_ID,
        normalizer_version=POLICY_NORMALIZER_VERSION,
        pinned_profile_id=evaluation.semantics_profile_id,
        pinned_digest=evaluation.semantics_profile_digest,
    )


class VerificationRuntime:
    """Evaluate one AtomicClaim and commit its Finding through the store port."""

    def __init__(
        self,
        *,
        resolver: EvidenceRequirementResolver,
        ledger: InMemoryEvidenceLedger,
        store: FindingStore,
        parser_versions: frozenset[str],
        checkers: Mapping[str, Checker] | None = None,
        profiles: SemanticsProfileRegistry | None = None,
    ) -> None:
        self.resolver = resolver
        self.ledger = ledger
        self._store = store
        self.parser_versions = parser_versions
        self.profiles = profiles if profiles is not None else SemanticsProfileRegistry()
        self._checkers: dict[str, Checker] = (
            {
                "core.exists.v1": _exists,
                "core.equals.v1": _equals,
                "core.in-set.v1": _single_record,
                "core.route-map-bound-to-peer.v1": _single_record,
                "core.compare-priority.v1": _single_record,
                FRR_PREFIX_MODEL.evaluator_id: _policy,
            }
            if checkers is None
            else dict(checkers)
        )

    @property
    def checker_ids(self) -> frozenset[str]:
        return frozenset(self._checkers)

    def committed_finding(self, finding_id: str) -> VerificationFinding | None:
        return self._store.get(finding_id)

    def is_committed(self, finding: VerificationFinding) -> bool:
        stored = self._store.get(finding.finding_id)
        return stored is not None and _decisive_content(stored) == _decisive_content(finding)

    def prepare_evidence(
        self, subject: ObjectIdentity, args: PredicateArgs, evaluation: EvaluationContext,
        *, case_id: str,
    ) -> tuple[tuple[EvidenceRecord, ...], dict[str, str]]:
        """Use scoped candidates and distinguish lifecycle exclusion from applicability."""
        domain = getattr(subject, "domain", None)
        # BGP 路由的检索键使用带查询语义的证明域：证据按覆盖域入库
        # （subject_key = 覆盖域），检索与 `route_support` 的判定域必须一致。
        if isinstance(subject, BgpRouteIdentity):
            domain = subject.proof_domain(default_route_query_semantics(subject.prefix))
        historical = evaluation.target_time is not None or evaluation.target_time_end is not None
        if isinstance(subject, RoutingPolicyIdentity) and isinstance(args, PolicyEvaluatesToArgs):
            scope = PolicyScope(
                device=subject.device, vrf=subject.vrf,
                afi_safi=subject.afi_safi, stage=subject.stage,
            )
            records = policy_candidates(self.ledger.all_for_case(case_id), scope, args)
        elif isinstance(domain, str):
            records = self.ledger.find(case_id, domain, include_invalid=True)
        else:
            records = ()
        invalid = {}
        eligible = []
        for record in records:
            events = self.ledger.invalidations(record.evidence_id)
            if any(event.kind is not InvalidationKind.SUPERSEDED for event in events):
                invalid[record.evidence_id] = "LEDGER.EVIDENCE_INVALID"
            elif events and not historical:
                invalid[record.evidence_id] = "LEDGER.EVIDENCE_SUPERSEDED"
            else:
                eligible.append(record)
        return tuple(eligible), invalid

    def verify(
        self,
        claim: AtomicClaim,
        evaluation: EvaluationContext,
        *,
        case_id: str,
        claim_id: str,
        requirements: EvidenceRequirementPlan,
        parser_version: str | None = None,
    ) -> VerificationFinding:
        subject, spec, args = self.resolver.validate_claim(claim)
        checker = self._checkers.get(spec.checker_id)
        if checker is None:
            raise UnsupportedCapability(spec.checker_id)
        records, invalid = self.prepare_evidence(subject, args, evaluation, case_id=case_id)
        parsers = (
            self.parser_versions
            if parser_version is None
            else (self.parser_versions & {parser_version})
        )
        profile = None
        reason = None
        detail = None
        if spec.semantic_model is not None and isinstance(subject, RoutingPolicyIdentity):
            resolution = resolve_policy_profile(
                self.profiles, spec, subject, evaluation, records,
                case_id=case_id, parsers=parsers,
            )
            profile = resolution.profile
            if profile is None:
                reason = resolution.reason_code
                detail = resolution.detail
            elif (evaluation.semantics_profile_id is None
                  or evaluation.semantics_profile_digest is None):
                reason = "PROFILE_PIN_MISSING"
        bundle = EvidenceBundle(case_id, records)
        if reason is None:
            outcome = checker(
                subject, args, bundle, evaluation, parsers, profile
            )
        else:
            outcome = CheckerOutcome(
                TruthValue.UNKNOWN,
                excluded_evidence_refs=tuple(sorted({record.evidence_id for record in records})),
                unresolved_reason=f"{reason} - {detail}" if detail else reason,
                reason_code=reason,
                evidence_reasons={
                    record.evidence_id: f"PROFILE.{reason}" for record in records
                },
            )
        positive = sorted(set(outcome.positive_evidence_refs))
        negative = sorted(set(outcome.negative_evidence_refs))
        proof_refs = set(positive + negative)
        _validate_outcome(outcome, subject, args, bundle, evaluation, parsers, profile)
        unreported = {record.evidence_id for record in records} - proof_refs
        reasons = {
            ref: outcome.evidence_reasons.get(ref, "CHECKER.NON_DECISIVE_EVIDENCE")
            for ref in unreported
        } | invalid
        finding = VerificationFinding(
            finding_id="pending",
            claim_id=claim_id,
            evaluation=evaluation,
            predicate_truth=outcome.predicate_truth,
            assertion_truth=assertion_truth(outcome.predicate_truth, claim.polarity),
            evidence_refs=sorted(proof_refs),
            positive_evidence_refs=list(positive),
            negative_evidence_refs=list(negative),
            excluded_evidence_refs=sorted(reasons),
            evidence_reasons=reasons,
            policy_action=outcome.actual_action if isinstance(outcome, PolicyCheckResult) else None,
            policy_sequence=(
                outcome.matched_sequence if isinstance(outcome, PolicyCheckResult) else None
            ),
            missing_requirements=[need.need_id for need in requirements.missing_needs]
            if outcome.predicate_truth is TruthValue.UNKNOWN
            else [],
            missing_facts=list(outcome.missing_facts),
            unresolved_reason=outcome.unresolved_reason,
            reason_code=outcome.reason_code,
            checker_id=spec.checker_id,
            checker_version=spec.checker_version,
        )
        # Finding 身份由**决定性内容**内容寻址：`unresolved_reason` 不在其中。
        # 原因（Phase 3 §6.6）：`unresolved_reason` 会被 P2-3/Phase 3 的取证失败注解
        # 就地追加（保持同一 finding_id），若让它参与哈希，注解后就出现“ID 不变但
        # 内容哈希漂移”的自相矛盾。这里的决定性字段 = claim + 上下文 + 真值 +
        # 正/负/排除证据引用 + 结构化缺口 + Checker 版本；人类可读的 `unresolved_reason`
        # 只作辅助说明，不改变这条 Finding 的身份。
        decisive = _decisive_content(finding)
        payload = json.dumps(
            [case_id, decisive],
            sort_keys=True,
            separators=(",", ":"),
        )
        return self._store.put_if_absent(
            finding.model_copy(update={"finding_id": "vf-" + sha256(payload.encode()).hexdigest()})
        )

    def annotate_finding(self, finding: VerificationFinding) -> VerificationFinding:
        r"""就地更新一条已提交的 Finding（P2-3 取证失败原因注解）。

        「无证据 ≠ 命题为假」：这条 Finding 仍是 `UNKNOWN`，只是把来源观测的
        执行失败原因（``ACQUISITION_FAILED[<status>]: <error_code>``）追加进
        `unresolved_reason`，让下游（ContextPack / L4）看得到“为什么没拿到证据”。
        身份（`finding_id`、断言真值、证据引用）严格不变，只增补原因文本。
        """
        return self._store.replace(finding)
