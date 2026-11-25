r"""Step 1-c：`EQUALS(BGP_PEER.session_state)` 的正反证明。

核心判据只有一条，但必须钉死：

> **显式属性不等** 是 `FALSE` 的证明；**属性缺失** 只是 `UNKNOWN`。
> `EQUALS` 不需要 `CLOSED_WORLD`，也不该借用 `EXISTS` 的缺失证明。

因此本文件同时覆盖两条容易走错的捷径：

- 把“没读到 `bgpState`”当成“状态不等于期望值”（漏读 → 误判 FALSE）；
- 把“不同时间各看到一个取值”当成“网络自相矛盾”（修复前后两次观测 → 误判
  INCONSISTENT）。
"""

from datetime import UTC, datetime, timedelta

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.network.capabilities import (
    READ_BGP_PEER,
    BgpPeerReadCapability,
    BgpPeerScope,
    BgpPeerSessionScope,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.network.frr import PEER_SESSION_SEMANTIC_MODEL_VERSION
from anthill.verification.args import EqualsArgs
from anthill.verification.checkers.core import EvidenceBundle, check_equals
from anthill.verification.objects import BgpPeerIdentity
from anthill.verification.requirements import (
    EvidenceRequirementResolver,
    RequirementResolution,
    RequirementRole,
)

CASE_ID = "case-peer"
PEER = "192.0.2.2"
MODEL = PEER_SESSION_SEMANTIC_MODEL_VERSION
PARSER = "containerlab-frr-v1"
TIME = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
IDENTITY = BgpPeerIdentity(device="CE", vrf="default", afi_safi="ipv4", peer=PEER)
EVALUATION = EvaluationContext(
    config_epoch="C1", state_epoch="S1", checker_model_version=MODEL
)


def claim(*, expected: str = "Established", attribute: str = "session_state") -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.EQUALS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity=IDENTITY.model_dump(mode="json"),
        ),
        scope=ClaimScope(device=IDENTITY.device),
        args={"attribute": attribute, "expected": expected},
    )


def capabilities(*, model: str = MODEL, parser: str = PARSER) -> CapabilityRegistry:
    return CapabilityRegistry(
        [BgpPeerReadCapability(parser_version=parser, semantic_model_version=model)]
    )


def listing_only() -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpPeerStatusCapability(
                parser_version=PARSER,
                semantic_model_version="bgp-peer-v1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )


def peer_evidence(
    state: str = "Established",
    *,
    evidence_id: str = "ev-1",
    peer: str = PEER,
    observed_at: datetime = TIME,
    config_epoch: str = "C1",
    state_epoch: str = "S1",
    parser: str = PARSER,
    model: str = MODEL,
    completeness: CoverageCompleteness = CoverageCompleteness.COMPLETE,
    fact: dict | None = None,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=f"obs-{evidence_id}",
        case_id=CASE_ID,
        subject_key=IDENTITY.domain,
        fact=fact
        if fact is not None
        else {
            "peer": peer,
            "session_state": state,
            "remote_as": 65001,
            "local_as": 65000,
            "last_reset_reason": None,
        },
        coverage=Coverage(
            domain=IDENTITY.domain,
            completeness=completeness,
            # 单对象读取固定 OPEN_WORLD：即使状态完整，也不能证明别的 Peer 不存在。
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(
            observed_at=observed_at, config_epoch=config_epoch, state_epoch=state_epoch
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=READ_BGP_PEER,
        parser_version=parser,
        semantic_model_version=model,
    )


def check(records: tuple[EvidenceRecord, ...], *, expected: str = "Established"):
    return check_equals(
        IDENTITY,
        EqualsArgs(attribute="session_state", expected=expected),
        EvidenceBundle(CASE_ID, records),
        EVALUATION,
        parser_versions=frozenset({PARSER}),
    )


# --------------------------------------------------------------- truth semantics


def test_observed_expected_value_is_true() -> None:
    record = peer_evidence("Established")

    result = check((record,))

    assert result.predicate_truth is TruthValue.TRUE
    assert result.positive_evidence_refs == (record.evidence_id,)
    assert result.negative_evidence_refs == ()
    assert result.unresolved_reason is None


@pytest.mark.parametrize("state", ["Active", "Idle", "OpenSent", "OpenConfirm", "Connect"])
def test_observed_other_value_is_false_without_any_closed_world(state: str) -> None:
    record = peer_evidence(state)

    result = check((record,))

    # 显式观测到另一个值就已经反驳了等值命题：不需要枚举邻居，也不需要闭域。
    assert result.predicate_truth is TruthValue.FALSE
    assert result.negative_evidence_refs == (record.evidence_id,)
    assert result.positive_evidence_refs == ()


def test_missing_attribute_is_unknown_not_false() -> None:
    # 事实适用，但读不出 session_state：这是缺口，不是“不等于”。
    record = peer_evidence(fact={"peer": PEER, "remote_as": 65001})

    result = check((record,))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.positive_evidence_refs == result.negative_evidence_refs == ()
    assert result.excluded_evidence_refs == (record.evidence_id,)
    assert result.reason_code == "PROOF_INSUFFICIENT"


def test_empty_bundle_is_unknown_with_its_own_reason() -> None:
    result = check(())

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.excluded_evidence_refs == ()
    assert result.unresolved_reason and "No applicable peer session evidence" in (
        result.unresolved_reason
    )


def test_fact_about_another_peer_is_not_a_witness() -> None:
    record = peer_evidence("Established", peer="192.0.2.9")

    result = check((record,))

    # 域相同、事实却写着别的地址：宁可当成缺口，也不用它裁决。
    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "PROOF_INSUFFICIENT"


# ------------------------------------------------------------ applicability gates


def test_neighbour_listing_evidence_never_satisfies_a_session_claim() -> None:
    listing_domain = BgpPeerScope(device="CE", vrf="default", afi_safi="ipv4").domain
    record = peer_evidence("Established").model_copy(
        update={
            "subject_key": listing_domain,
            "coverage": Coverage(
                domain=listing_domain,
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
        }
    )

    result = check((record,))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.excluded_evidence_refs == (record.evidence_id,)


@pytest.mark.parametrize(
    "overrides",
    [
        {"config_epoch": "C2"},
        {"state_epoch": "S2"},
        {"model": "another-model"},
        {"parser": "another-parser"},
    ],
)
def test_incompatible_versions_are_excluded_not_negated(overrides) -> None:
    record = peer_evidence("Active", **overrides)

    result = check((record,))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.excluded_evidence_refs == (record.evidence_id,)


def test_configuration_origin_cannot_judge_runtime_state() -> None:
    record = peer_evidence("Active").model_copy(update={"origin": EvidenceOrigin.EXPLICIT_CONFIG})

    result = check((record,))

    assert result.predicate_truth is TruthValue.UNKNOWN


def test_partial_coverage_is_still_a_valid_witness() -> None:
    record = peer_evidence(
        "Established", completeness=CoverageCompleteness.PARTIAL
    )

    result = check((record,))

    # 单对象属性型谓词不要求全表覆盖：目标字段读全了就够了。
    assert result.predicate_truth is TruthValue.TRUE


# ------------------------------------------------------------- conflicting values


def test_two_values_from_different_times_are_unknown_not_inconsistent() -> None:
    before = peer_evidence("Active", evidence_id="ev-before", observed_at=TIME)
    after = peer_evidence(
        "Established", evidence_id="ev-after", observed_at=TIME + timedelta(minutes=5)
    )

    result = check((before, after))

    # 修复前后各看了一眼，不是“网络自相矛盾”。
    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.positive_evidence_refs == result.negative_evidence_refs == ()
    assert result.excluded_evidence_refs == ("ev-after", "ev-before")
    assert result.unresolved_reason and "cannot be compared" in result.unresolved_reason


def test_different_epoch_states_do_not_imply_inconsistent() -> None:
    r"""不同 Epoch 的两条状态观测不构成矛盾，也不会挑“看起来更新”的那条。

    与 $\chi$ 的 `state_epoch` 不一致的那条在适用性闸就被排除，剩下的一条单独
    给出确定结论。`INCONSISTENT` 只属于“同一可比较上下文里的两个取值”，
    把跨 Epoch 的两条记录硬凑成矛盾，等于把一次配置变更读成网络自相矛盾。
    """
    current = peer_evidence("Active", evidence_id="ev-current", state_epoch="S1")
    later = peer_evidence("Established", evidence_id="ev-later", state_epoch="S2")

    result = check((current, later))

    assert result.predicate_truth is TruthValue.FALSE
    assert result.negative_evidence_refs == ("ev-current",)
    assert result.positive_evidence_refs == ()
    assert result.excluded_evidence_refs == ("ev-later",)


def test_two_values_in_one_comparable_context_are_inconsistent() -> None:
    up = peer_evidence("Established", evidence_id="ev-up")
    down = peer_evidence("Active", evidence_id="ev-down")

    result = check((up, down))

    assert result.predicate_truth is TruthValue.INCONSISTENT
    assert result.positive_evidence_refs == ("ev-up",)
    assert result.negative_evidence_refs == ("ev-down",)
    assert result.excluded_evidence_refs == ()


# ------------------------------------------------------------------ requirement


def resolve(registry: CapabilityRegistry, record_claim: AtomicClaim | None = None):
    resolver = EvidenceRequirementResolver(registry)
    return resolver.resolve(record_claim or claim(), EVALUATION, case_id=CASE_ID)


def test_requirement_plans_exactly_one_exact_peer_read() -> None:
    plan = resolve(capabilities())

    (need,) = plan.missing_needs
    assert need.need_id == "bgp_peer.session_state"
    assert need.role is RequirementRole.MANDATORY
    # 正反两个方向共享同一条观测需求：显式不等本身就能支持 FALSE。
    assert plan.positive_proof_needs == plan.negative_proof_needs == plan.missing_needs

    (option,) = plan.query_options
    assert option.operation == READ_BGP_PEER
    assert option.device == "CE"
    assert option.args == {"peer": PEER}
    # 会话视图没有表维度：作用域里不能凭空多一个 table。
    assert option.scope.table is None
    assert option.need_ids == [need.need_id]
    assert plan.unimplemented is False


def test_peer_enumeration_cannot_satisfy_exact_peer_requirement() -> None:
    r"""邻居枚举能力无法为单 Peer 会话需求规划出查询候选。

    注意这里 `unimplemented is False`：需求**是**实现了的，只是当前没有任何
    能力满足它。把这两种情况合并成 `unimplemented=True`，会把“能力缺失”
    误报成“规则没写”，从而掩盖真正该补的能力。
    """
    plan = resolve(listing_only())

    assert plan.query_options == []
    assert plan.unimplemented is False
    assert plan.unresolved_reason and "listing neighbours" in plan.unresolved_reason


def test_existing_peer_evidence_satisfies_the_need_without_a_read() -> None:
    resolver = EvidenceRequirementResolver(capabilities())

    plan = resolver.resolve(
        claim(), EVALUATION, case_id=CASE_ID, evidence=(peer_evidence("Established"),)
    )

    assert plan.satisfied_needs == {"bgp_peer.session_state": ["ev-1"]}
    assert plan.query_options == []
    assert plan.missing_needs == []


def test_wrong_semantic_model_leaves_no_read_path() -> None:
    # 证据由 bgp-peer-session-v1 解释，评估上下文却要求另一个模型：
    # 既不能复用旧证据，也不能规划一次注定不适用的读取。
    other = EVALUATION.model_copy(update={"checker_model_version": "another-model"})

    plan = EvidenceRequirementResolver(capabilities()).resolve(
        claim(), other, case_id=CASE_ID
    )

    assert plan.query_options == []
    assert plan.unresolved_reason and "semantic model" in plan.unresolved_reason


def test_unknown_target_epoch_is_a_prerequisite() -> None:
    plan = EvidenceRequirementResolver(capabilities()).resolve(
        claim(),
        EvaluationContext(checker_model_version=MODEL),
        case_id=CASE_ID,
    )

    (binding,) = plan.missing_needs
    assert binding.need_id == "evaluation.epochs"
    assert binding.role is RequirementRole.UNRESOLVED_BINDING
    assert plan.query_options == []


def test_attribute_without_a_domain_is_unimplemented() -> None:
    r"""直接调用需求规则，绕过谓词层对属性名的校验。

    `remote_as` 目前会在 `validate_attribute_value` 就被拒；这里验证的是
    “万一属性域被注册而事实白名单没跟上”时，规则仍然不会凭空规划一次读取。
    """
    from anthill.verification.requirements import BgpPeerRequirementRule

    request = RequirementResolution(
        claim=claim(),
        subject=IDENTITY,
        args=EqualsArgs(attribute="remote_as", expected="65001"),
        evaluation=EVALUATION,
        case_id=CASE_ID,
        evidence=(),
        parser_version=None,
        capabilities=capabilities(),
    )

    plan = BgpPeerRequirementRule().resolve(request)

    assert plan.unimplemented is True
    assert plan.query_options == []
    assert plan.unresolved_reason and "NO_PEER_ATTRIBUTE_CONTRACT" in plan.unresolved_reason


def test_identity_domain_matches_the_capability_scope_domain() -> None:
    # 两处各写一段 JSON 编码，必须逐字节一致；否则证据永远落不进 Claim 的域。
    scope = BgpPeerSessionScope(device="CE", vrf="default", afi_safi="ipv4", peer=PEER)

    assert IDENTITY.domain == scope.domain


def test_unregistered_peer_attribute_is_rejected_at_claim_validation() -> None:
    with pytest.raises(ContractViolation):
        EvidenceRequirementResolver(capabilities()).resolve(
            claim(attribute="remote_as", expected="65001"), EVALUATION, case_id=CASE_ID
        )


def test_distinct_unequal_values_both_refute_the_same_atomic_claim() -> None:
    idle = peer_evidence("Idle", evidence_id="idle")
    active = peer_evidence("Active", evidence_id="active")
    result = check((idle, active, active))

    assert result.predicate_truth is TruthValue.FALSE
    assert result.positive_evidence_refs == ()
    assert result.negative_evidence_refs == ("active",)
    assert result.evidence_reasons == {"idle": "CHECKER.ALTERNATIVE_PROOF_NOT_SELECTED"}
    assert result == check((active, idle))


def test_conflict_uses_only_a_comparable_opposing_pair() -> None:
    yes = peer_evidence("Established", evidence_id="yes")
    no = peer_evidence("Active", evidence_id="no")
    later = peer_evidence("Idle", evidence_id="earlier-id", observed_at=TIME + timedelta(seconds=1))
    result = check((later, yes, no))

    assert result.predicate_truth is TruthValue.INCONSISTENT
    assert result.positive_evidence_refs == ("yes",)
    assert result.negative_evidence_refs == ("no",)
    assert result.evidence_reasons == {"earlier-id": "CHECKER.ALTERNATIVE_PROOF_NOT_SELECTED"}


def test_evidence_reasons_distinguish_epoch_unknown_and_conflict() -> None:
    base = peer_evidence("Established")
    candidates = tuple(
        base.model_copy(update={
            "evidence_id": evidence_id,
            "version": base.version.model_copy(update={"config_epoch": epoch}),
        })
        for evidence_id, epoch in (("unknown", None), ("conflict", "different"))
    )

    result = check(candidates)
    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.evidence_reasons == {
        "unknown": "APPLICABILITY.VERSION_UNKNOWN",
        "conflict": "APPLICABILITY.VERSION_CONFLICT",
    }


@pytest.mark.parametrize(
    ("truth", "positive", "negative", "excluded", "case"),
    [
        (TruthValue.TRUE, (), (), (), "structure"),
        (TruthValue.FALSE, ("yes",), (), (), "structure"),
        (TruthValue.INCONSISTENT, ("yes",), (), (), "structure"),
        (TruthValue.INCONSISTENT, ("yes",), ("no",), (), "temporal"),
        (TruthValue.TRUE, ("missing",), (), (), "membership"),
        (TruthValue.TRUE, ("other-case",), (), (), "membership"),
        (TruthValue.TRUE, ("yes",), (), ("yes",), "overlap"),
        (TruthValue.TRUE, ("no",), (), (), "direction"),
        (TruthValue.UNKNOWN, ("yes",), (), (), "structure"),
    ],
)
def test_runtime_rejects_ungrounded_checker_outcomes(
    truth, positive, negative, excluded, case,
) -> None:
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.verification.checkers.core import CheckerOutcome
    from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
    from anthill.verification.requirements import EvidenceRequirementPlan

    ledger = InMemoryEvidenceLedger()
    ledger.append_once(peer_evidence("Established", evidence_id="yes"))
    ledger.append_once(peer_evidence(
        "Active", evidence_id="no", observed_at=TIME + timedelta(seconds=int(case == "temporal")),
    ))
    ledger.append_once(peer_evidence("Established", evidence_id="other-case").model_copy(
        update={"case_id": "other-case"}
    ))

    def checker(*_):
        return CheckerOutcome(truth, positive, negative, excluded)

    store = MemoryFindingStore()
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(capabilities()), ledger=ledger, store=store,
        parser_versions=frozenset({PARSER}), checkers={"core.equals.v1": checker},
    )
    with pytest.raises(ContractViolation, match="ungrounded|proof conditions|incomparable"):
        runtime.verify(
            claim(), EVALUATION, case_id=CASE_ID, claim_id="claim",
            requirements=EvidenceRequirementPlan(),
        )
    assert not store.all()
