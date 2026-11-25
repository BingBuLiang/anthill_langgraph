"""Single-claim verification using the domain contracts and installed checkers."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from typing import Protocol

from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import TruthValue
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.verification.args import (
    EqualsArgs,
    ExistsArgs,
    PolicyEvaluatesToArgs,
    PredicateArgs,
)
from anthill.verification.checkers.core import EvidenceBundle, check_equals, check_exists
from anthill.verification.checkers.policy import (
    FRR_PREFIX_MODEL,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.objects import (
    BgpPeerIdentity,
    BgpRouteIdentity,
    ObjectIdentity,
    RoutingPolicyIdentity,
)
from anthill.verification.requirements import EvidenceRequirementPlan, EvidenceRequirementResolver
from anthill.verification.semantics import SemanticsProfile
from anthill.verification.truth import assertion_truth


@dataclass(frozen=True, slots=True)
class CheckerOutcome:
    """Polarity-neutral result shared by installed checker adapters."""

    predicate_truth: TruthValue
    positive_evidence_refs: tuple[str, ...] = ()
    negative_evidence_refs: tuple[str, ...] = ()
    excluded_evidence_refs: tuple[str, ...] = ()
    unresolved_reason: str | None = None
    missing_facts: tuple[str, ...] = ()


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
    def put_if_absent(self, finding: VerificationFinding) -> VerificationFinding: ...

    def replace(self, finding: VerificationFinding) -> VerificationFinding: ...


class MemoryFindingStore:
    def __init__(self) -> None:
        self._findings: dict[str, VerificationFinding] = {}
        self._lock = Lock()

    def put_if_absent(self, finding: VerificationFinding) -> VerificationFinding:
        with self._lock:
            saved = self._findings.setdefault(finding.finding_id, finding.model_copy(deep=True))
            if saved != finding:
                raise ContractViolation(f"finding ID collision: {finding.finding_id}")
            return saved.model_copy(deep=True)

    def replace(self, finding: VerificationFinding) -> VerificationFinding:
        r"""就地替换一条**已提交存在**的 Finding（P2-3 取证失败注解）。

        与 `put_if_absent` 不同，本方法是**更新**语义：仅用于把一条已入库的 UNKNOWN
        Finding 换成同一 `finding_id`、追加了 `unresolved_reason` 注解的副本。
        要求记录必须已存在（找不到就报契约错误，绝不静默新建），且 `finding_id`
        严格保持不变——注解不改变这条 Finding 的身份与真值，只补一句“为什么没拿到
        证据”的原因。
        """
        with self._lock:
            if finding.finding_id not in self._findings:
                raise ContractViolation(
                    f"cannot replace missing finding: {finding.finding_id}"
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
    result = check_exists(subject, args, evidence, evaluation, parser_versions=parsers)
    return CheckerOutcome(
        result.predicate_truth,
        result.positive_evidence_refs,
        result.negative_evidence_refs,
        result.excluded_evidence_refs,
        result.unresolved_reason,
    )


def _equals(
    subject: ObjectIdentity,
    args: PredicateArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    parsers: frozenset[str],
    _profile: SemanticsProfile | None,
) -> CheckerOutcome:
    r"""`core.equals.v1` 适配器：只转述判定，不叠加断言极性。

    `check_equals` 返回的 `EqualsCheckResult` **没有** `assertion_truth`，
    这里也不补一个：极性只由 `verify()` 用
    `assertion_truth(predicate_truth, claim.polarity)` 叠加一次。
    适配器若自己翻一次，否定断言会被翻两次，直接回到“负向断言总是成立”。

    `profile` 不参与：属性等值的语义由属性契约（`PEER_EQUALS_ATTRIBUTES`）
    与能力声明决定，不需要策略语义 Profile。传进来的 `None` 不是缺失。
    """
    if not isinstance(subject, BgpPeerIdentity) or not isinstance(args, EqualsArgs):
        raise ContractViolation("EQUALS checker received an incompatible subject or args")
    result = check_equals(subject, args, evidence, evaluation, parser_versions=parsers)
    return CheckerOutcome(
        result.predicate_truth,
        result.positive_evidence_refs,
        result.negative_evidence_refs,
        result.excluded_evidence_refs,
        result.unresolved_reason,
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
    refs = outcome.evidence_refs
    reasons = (outcome.reason_code, outcome.unresolved_reason)
    return CheckerOutcome(
        outcome.predicate_truth,
        refs if outcome.predicate_truth is TruthValue.TRUE else (),
        refs if outcome.predicate_truth is TruthValue.FALSE else (),
        tuple(sorted({record.evidence_id for record in evidence.records} - set(refs))),
        " - ".join(reason for reason in reasons if reason) or None,
        outcome.missing_facts,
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
    ) -> None:
        self.resolver = resolver
        self.ledger = ledger
        self._store = store
        self.parser_versions = parser_versions
        self._checkers: dict[str, Checker] = (
            {
                "core.exists.v1": _exists,
                "core.equals.v1": _equals,
                FRR_PREFIX_MODEL.evaluator_id: _policy,
            }
            if checkers is None
            else dict(checkers)
        )

    @property
    def checker_ids(self) -> frozenset[str]:
        return frozenset(self._checkers)

    def verify(
        self,
        claim: AtomicClaim,
        evaluation: EvaluationContext,
        *,
        case_id: str,
        claim_id: str,
        requirements: EvidenceRequirementPlan,
        profile: SemanticsProfile | None = None,
        parser_version: str | None = None,
    ) -> VerificationFinding:
        subject, spec, args = self.resolver.validate_claim(claim)
        checker = self._checkers.get(spec.checker_id)
        if checker is None:
            raise UnsupportedCapability(spec.checker_id)
        domain = getattr(subject, "domain", None)
        # 历史（非 CURRENT）声明允许复用已被取代/失效的历史证据（事后归因）；当前
        # 快照只读活跃证据。`include_invalid` 只放开“历史复用”，绝不把失效证据当当前状态。
        historical = evaluation.target_time is not None or evaluation.target_time_end is not None
        records = (
            (
                self.ledger.all_for_case(case_id)
                if historical
                else self.ledger.active_for_case(case_id)
            )
            if isinstance(subject, RoutingPolicyIdentity)
            else (
                self.ledger.find(case_id, domain, include_invalid=historical)
                if isinstance(domain, str)
                else ()
            )
        )
        parsers = (
            self.parser_versions
            if parser_version is None
            else (self.parser_versions & {parser_version})
        )
        outcome = checker(
            subject, args, EvidenceBundle(case_id, records), evaluation, parsers, profile
        )
        positive = outcome.positive_evidence_refs
        negative = outcome.negative_evidence_refs
        proof_refs = set(positive + negative)
        if not proof_refs.issubset(record.evidence_id for record in records) or (
            outcome.predicate_truth is not TruthValue.UNKNOWN and not proof_refs
        ):
            raise ContractViolation("checker returned an ungrounded result")
        finding = VerificationFinding(
            finding_id="pending",
            claim_id=claim_id,
            evaluation=evaluation,
            predicate_truth=outcome.predicate_truth,
            assertion_truth=assertion_truth(outcome.predicate_truth, claim.polarity),
            evidence_refs=sorted(proof_refs),
            positive_evidence_refs=list(positive),
            negative_evidence_refs=list(negative),
            excluded_evidence_refs=list(outcome.excluded_evidence_refs),
            missing_requirements=[need.need_id for need in requirements.missing_needs]
            if outcome.predicate_truth is TruthValue.UNKNOWN
            else [],
            missing_facts=list(outcome.missing_facts),
            unresolved_reason=outcome.unresolved_reason,
            checker_version=spec.checker_id,
        )
        payload = json.dumps(
            [case_id, finding.model_dump(mode="json", exclude={"finding_id"})],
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
