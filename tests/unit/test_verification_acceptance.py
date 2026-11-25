r"""验收场景测试：L3 验证层的十条行为判据（编号与清单一致）。

本文件把设计文档里"必须成立的行为"固化为可执行断言。每个用例只通过公开入口
观察行为——`check_exists`、`check_policy_evaluates_to`、`ObjectSchemaRegistry`、
`PredicateRegistry`、`EvidenceRequirementResolver`、`source_observation_ids`——
不读取内部字段，因此实现重构时这些用例仍然有效。

| 编号 | 判据 | 关键断言 |
| --- | --- | --- |
| 1 | 见证 + PARTIAL → TRUE | 覆盖不足不妨碍正向见证 |
| 2 | 空结果 + PARTIAL → UNKNOWN | 不产出 Evidence，也不得读成 FALSE |
| 3 | 空结果 + COMPLETE/CLOSED_WORLD → FALSE | 闭域完全覆盖才是否定证明 |
| 4 | NOT EXISTS 只翻转断言 | `predicate=FALSE`、`assertion=TRUE` |
| 5 | args 缺必需字段 → 契约错误 | `InvalidClaim`，不是 `UNKNOWN` |
| 6 | 缺身份键 → 对象发现 | `IncompleteObjectIdentity` + `missing_keys` |
| 7 | 跨 VRF / 跨 Epoch 不合并 | 不进 `INCONSISTENT`，进排除集 |
| 8 | 未支持语义 → UNKNOWN | 不得回落成隐式 `DENY` |
| 9 | 条目可 TRUE，根因不自动成立 | 绑定是另一条 Claim，需求仍有缺口 |
| 10 | 同源两个 span 不是两次取证 | 独立性按 `observation_id` 去重 |
"""

import json
from datetime import UTC, datetime
from ipaddress import IPv4Network
from pathlib import Path

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import (
    AssertionPolarity,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    ObservationStatus,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.contracts.evidence import (
    ConfigPath,
    Coverage,
    EvaluationContext,
    EvidenceRecord,
    VersionAnchor,
)
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.network.frr import CONFIG_PARSER_VERSION, CONFIG_SEMANTIC_MODEL_VERSION
from anthill.verification.args import ExistsArgs, PolicyEvaluatesToArgs
from anthill.verification.checkers.core import CheckerOutcome, EvidenceBundle, check_exists
from anthill.verification.checkers.policy import (
    POLICY_MODEL_VERSION,
    PolicyCheckResult,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.objects import (
    BgpRouteIdentity,
    IncompleteObjectIdentity,
    ObjectSchemaRegistry,
    default_route_query_semantics,
)
from anthill.verification.predicates import build_first_registry
from anthill.verification.requirements import EvidenceRequirementResolver
from anthill.verification.semantics import SemanticsProfile
from anthill.verification.truth import assertion_truth

TIME = datetime(2026, 2, 1, tzinfo=UTC)
CASE_ID = "case"
PARSER_VERSION = "parser-1"
MODEL_VERSION = "bgp-1"
PREFIX = "192.0.2.0/24"

SUBJECT = BgpRouteIdentity(
    device="CE",
    vrf="default",
    afi_safi="ipv4",
    table="loc_rib",
    prefix=IPv4Network(PREFIX),
)
# 实时校验键 = 身份域 + 前缀查询语义（/24 → EXACT_PREFIX）。
PROOF = SUBJECT.proof_domain(default_route_query_semantics(SUBJECT.prefix))
EVALUATION = EvaluationContext(
    config_epoch="C1", state_epoch="S1", checker_model_version=MODEL_VERSION
)

# 策略侧：真实出厂档默认不批准任何平台版本，测试就地放行一个确切版本。
PROFILE = SemanticsProfile.from_yaml(
    Path(__file__).resolve().parents[2] / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
).model_copy(update={"platform_versions": ("10.6.0",)})
POLICY_SCOPE = PolicyScope(device="CE", vrf="default", afi_safi="ipv4", stage="bgp_import")
POLICY_NAME = "FROM-ISP"
POLICY_EVALUATION = EvaluationContext(
    config_epoch="C1",
    state_epoch="S1",
    checker_model_version=POLICY_MODEL_VERSION,
)


# --------------------------------------------------------------------------- #
# 构造工具：证据走完整 L2 链路（网关 → 解释器 → Ledger），不在测试里手搓事实。
# --------------------------------------------------------------------------- #


async def read_route_evidence(
    routes: list[dict[str, object]] | None, completeness: str
) -> tuple[EvidenceRecord, ...]:
    """执行一次 READ_BGP_ROUTE 观测并返回其提炼出的证据记录。"""
    catalog = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version=PARSER_VERSION,
                semantic_model_version=MODEL_VERSION,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )
    request = ReadRequest(
        request_id="read-1",
        case_id=CASE_ID,
        device=SUBJECT.device,
        operation=READ_BGP_ROUTE,
        scope=ReadScope(vrf=SUBJECT.vrf, afi_safi=SUBJECT.afi_safi, table="loc_rib"),
        args={"prefix": PREFIX},
    )
    payload: dict[str, object] = (
        {}
        if routes is None
        else {
            "scope": SUBJECT.model_dump(mode="json", exclude_none=True),
            "routes": routes,
            "completeness": completeness,
            "config_epoch": "C1",
            "state_epoch": "S1",
        }
    )
    gateway = FakeReadGateway(
        {
            (SUBJECT.device, READ_BGP_ROUTE): FakeResponse(
                status=ObservationStatus.SUCCEEDED, payload=payload
            )
        }
    )
    observation = await gateway.read(request)
    return ObservationInterpreter(catalog).interpret(request, observation)


def route_record(
    *,
    evidence_id: str,
    present: bool,
    completeness: CoverageCompleteness,
    observation_id: str | None = None,
) -> EvidenceRecord:
    """直接构造一条路由证据，用于跨域/跨 Epoch 等无法由单次读取产生的场景。"""
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id or f"obs-{evidence_id}",
        case_id=CASE_ID,
        subject_key=PROOF,
        fact={"prefix": PREFIX, "present": present, "selection": "selected"},
        coverage=Coverage(
            domain=PROOF,
            completeness=completeness,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version=PARSER_VERSION,
        semantic_model_version=MODEL_VERSION,
    )


def run_exists(
    records: tuple[EvidenceRecord, ...],
    *,
    evaluation: EvaluationContext = EVALUATION,
) -> CheckerOutcome:
    return check_exists(
        SUBJECT,
        # selection 只允许 selected/any；默认值即 selected。
        ExistsArgs(),
        EvidenceBundle(CASE_ID, records),
        evaluation,
        parser_versions={PARSER_VERSION},
    )


# --------------------------------------------------------------------------- #
# 1. EXISTS：找到路由 + PARTIAL Coverage → TRUE
# --------------------------------------------------------------------------- #


async def test_01_partial_coverage_witness_is_true() -> None:
    """存在性命题只有一个方向的证明要求：看到就是看到，不需要看全。

    覆盖不足会限制"证明不存在"的能力，但不影响"已经看到某条记录"的效力。
    """
    records = await read_route_evidence([{"prefix": PREFIX}], "PARTIAL")
    assert len(records) == 1

    result = run_exists(records)

    assert result.predicate_truth is TruthValue.TRUE
    assert result.positive_evidence_refs == (records[0].evidence_id,)
    # 单条见证已足够，不需要额外的负向依据。
    assert result.negative_evidence_refs == ()
    assert result.excluded_evidence_refs == ()
    assert result.unresolved_reason is None


# --------------------------------------------------------------------------- #
# 2. EXISTS：空 {} + PARTIAL Coverage → UNKNOWN
# --------------------------------------------------------------------------- #


async def test_02_partial_coverage_without_witness_is_unknown() -> None:
    """分页/截断导致的"没查到"，只是没查全，不是"不存在"。

    这一条连 Evidence 都不会产生：L2 能力在"空结果 + 覆盖不足"时返回
    `INCOMPLETE` 而拒绝伪造缺失事实。因此 Checker 面对的是空切片，
    必须给出带原因的 UNKNOWN，而不是 FALSE。
    """
    records = await read_route_evidence([], "PARTIAL")
    assert records == (), "覆盖不足的空结果不得被写成'不存在'的证据"

    result = run_exists(records)

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.positive_evidence_refs == ()
    assert result.negative_evidence_refs == ()
    assert result.excluded_evidence_refs == ()
    # 原因必须指向"缺少可用见证或完整的闭域缺失证明"。
    assert result.unresolved_reason is not None
    assert "closed-world absence proof" in result.unresolved_reason


# --------------------------------------------------------------------------- #
# 3. EXISTS：空 {} + COMPLETE / CLOSED_WORLD / 精确域 → FALSE
# --------------------------------------------------------------------------- #


async def test_03_complete_closed_world_absence_is_false() -> None:
    """三个条件同时成立时才允许把"没查到"读成"不存在"：
    完全覆盖（COMPLETE）、闭域语义（CLOSED_WORLD）、覆盖域等于精确路由域。
    """
    records = await read_route_evidence([], "COMPLETE")
    assert len(records) == 1

    result = run_exists(records)

    assert result.predicate_truth is TruthValue.FALSE
    assert result.positive_evidence_refs == ()
    assert result.negative_evidence_refs == (records[0].evidence_id,)
    assert result.excluded_evidence_refs == ()


# --------------------------------------------------------------------------- #
# 4. NOT EXISTS：第三种情况下 predicate_truth=FALSE、assertion_truth=TRUE
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("predicate", "expected"),
    [
        (TruthValue.TRUE, TruthValue.FALSE),
        (TruthValue.FALSE, TruthValue.TRUE),
        (TruthValue.UNKNOWN, TruthValue.UNKNOWN),
        (TruthValue.INCONSISTENT, TruthValue.INCONSISTENT),
    ],
)
def test_04_not_exists_flips_only_the_assertion(predicate, expected) -> None:
    assert assertion_truth(predicate, AssertionPolarity.NEGATIVE) is expected
    assert assertion_truth(predicate, AssertionPolarity.POSITIVE) is predicate


# --------------------------------------------------------------------------- #
# 5. args 缺必需字段 → ContractViolation，而非 Truth UNKNOWN
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("predicate", "object_type", "identity", "args", "missing_field"),
    [
        pytest.param(
            PredicateName.EQUALS,
            ObjectType.BGP_PEER,
            {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.1"},
            {"attribute": "session_state"},
            "expected",
            id="equals-missing-expected",
        ),
        pytest.param(
            PredicateName.POLICY_EVALUATES_TO,
            ObjectType.ROUTING_POLICY,
            {
                "device": "CE",
                "vrf": "default",
                "afi_safi": "ipv4",
                "stage": "bgp_import",
                "policy_name": POLICY_NAME,
            },
            {"expected_action": "DENY", "input_prefix": "10.10.10.0/24"},
            "policy_name",
            id="policy-missing-name",
        ),
    ],
)
def test_05_missing_required_args_is_a_contract_error_not_unknown(
    predicate: PredicateName,
    object_type: ObjectType,
    identity: dict[str, str],
    args: dict[str, str],
    missing_field: str,
) -> None:
    """Schema 不合法的输入必须在 Validate 门禁被拒绝。

    把它降级成 `UNKNOWN` 会把"调用方写错了"伪装成"网络状态未知"，
    使真正需要补取证与需要修代码的情形无法区分。
    """
    claim = AtomicClaim(
        predicate=predicate,
        subject=ObjectRef(object_type=object_type, identity=identity),
        args=args,
        scope=ClaimScope(device="CE"),
    )

    with pytest.raises(InvalidClaim) as exc_info:
        build_first_registry().validate(claim)

    error = exc_info.value
    assert isinstance(error, ContractViolation)
    assert error.code == "INVALID_CLAIM"
    assert "invalid predicate args" in str(error)
    assert missing_field in str(error)


# --------------------------------------------------------------------------- #
# 6. 对象缺 peer / vrid → 对象 Schema 错误，Agent 应先做对象发现
# --------------------------------------------------------------------------- #


def test_06_missing_identity_keys_require_object_discovery() -> None:
    """不知道对端地址或 VRID 时不能猜一个主键补齐 Schema。

    异常必须带上缺失键集合，编排器据此发起对象发现，而不是把缺键
    当成"该对象不存在"的负向结论。
    """
    registry = ObjectSchemaRegistry()

    with pytest.raises(IncompleteObjectIdentity) as peer_exc:
        registry.validate_object(
            ObjectRef(object_type=ObjectType.BGP_PEER, identity={"device": "CE"})
        )

    assert isinstance(peer_exc.value, ContractViolation)
    assert peer_exc.value.object_type is ObjectType.BGP_PEER
    assert peer_exc.value.missing_keys == frozenset({"vrf", "afi_safi", "peer"})
    assert "Discover the object first" in str(peer_exc.value)

    with pytest.raises(IncompleteObjectIdentity) as vrrp_exc:
        registry.validate_object(
            ObjectRef(
                object_type=ObjectType.VRRP_INSTANCE,
                identity={"device": "CE", "interface": "Gi0/0"},
            )
        )

    assert vrrp_exc.value.missing_keys == frozenset({"vrid", "family"})


# --------------------------------------------------------------------------- #
# 7. 证据跨 VRF / 跨 Epoch → 不合并为 INCONSISTENT；报告适用性缺口
# --------------------------------------------------------------------------- #


def _cross_vrf_absence() -> EvidenceRecord:
    """同一前缀在另一个 VRF 里的空结果：不是对同一张表的两次测量。"""
    other = SUBJECT.model_copy(update={"vrf": "blue"})
    other_proof = other.proof_domain(default_route_query_semantics(other.prefix))
    return route_record(
        evidence_id="absence-blue",
        present=False,
        completeness=CoverageCompleteness.COMPLETE,
    ).model_copy(
        update={
            "subject_key": other_proof,
            "coverage": Coverage(
                domain=other_proof,
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
        }
    )


def _cross_epoch_absence() -> EvidenceRecord:
    """同一张表但状态 Epoch 不同：修复前后各看了一眼，不构成矛盾。"""
    return route_record(
        evidence_id="absence-S2",
        present=False,
        completeness=CoverageCompleteness.COMPLETE,
    ).model_copy(
        update={"version": VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S2")}
    )


@pytest.mark.parametrize(
    "inapplicable",
    [_cross_vrf_absence, _cross_epoch_absence],
    ids=["cross-vrf", "cross-epoch"],
)
def test_07_inapplicable_opposition_never_becomes_inconsistency(inapplicable) -> None:
    """`INCONSISTENT` 只在同一可比较上下文里成立。

    跨 VRF / 跨 Epoch 的记录连"谈的是不是同一个命题"都不成立，
    只能被排除，不能和见证组成"网络内部矛盾"。
    """
    witness = route_record(
        evidence_id="witness", present=True, completeness=CoverageCompleteness.PARTIAL
    )
    conflicting = inapplicable()

    result = run_exists((witness, conflicting))

    # 不可合并 → 不得判 INCONSISTENT，见证照常成立。
    assert result.predicate_truth is not TruthValue.INCONSISTENT
    assert result.predicate_truth is TruthValue.TRUE
    assert result.positive_evidence_refs == ("witness",)
    assert result.negative_evidence_refs == ()
    # 缺口以"被排除"的形式报告，而不是被静默丢弃。
    assert result.excluded_evidence_refs == (conflicting.evidence_id,)

    # 只有这份不适用证据时，系统必须承认缺证据，而不是猜一个方向。
    gap = run_exists((conflicting,))
    assert gap.predicate_truth is TruthValue.UNKNOWN
    assert gap.unresolved_reason is not None
    assert gap.excluded_evidence_refs == (conflicting.evidence_id,)


# --------------------------------------------------------------------------- #
# 8. 明示 unsupported route-map 动作 → UNKNOWN + reason；不得当作 DENY
# --------------------------------------------------------------------------- #


def make_policy_records(
    *, unsupported: list[str], action: str = "DENY", digest: str = "sha256:" + "a" * 64
) -> tuple[EvidenceRecord, ...]:
    """一次配置观测切出的逐对象 EXPLICIT_CONFIG 事实：1 条 deny 序列 + 引用的 P 前缀表。

    `unsupported` 会以 Slicer 的 `unsupported_features` 形状保留在事件条目上，
    模拟"归一化器对未建模子句显式告警"。
    """
    domain = POLICY_SCOPE.subject_key(POLICY_NAME)
    version = VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1")
    seq = EvidenceRecord(
        evidence_id="policy-seq-5",
        observation_id="config-read",
        case_id=CASE_ID,
        subject_key=domain,
        fact={
            "kind": "route_map_sequence",
            "device": "CE",
            "route_map": POLICY_NAME,
            "sequence": 5,
            "policy_sequences": [5],
            "action": action,
            "match": {"kind": "PREFIX_LIST_REF", "name": "P"},
            "vrf": "default",
            "afi_safi": "ipv4",
            "stage": "bgp_import",
            "normalization_complete": True,
            "unsupported_features": list(unsupported),
            "platform_version": "10.6.0",
        },
        coverage=Coverage(
            domain=domain,
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=version,
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        source_config_digest=digest,
        capability="READ_DEVICE_CONFIG",
        source_span=ConfigPath(
            blocks=(), section="bgp", view="bgpd", line_start=1, line_end=1,
            raw_line_start=1, raw_line_end=1,
        ),
    )
    pl = EvidenceRecord(
        evidence_id="policy-prefix:P",
        observation_id="config-read",
        case_id=CASE_ID,
        subject_key=json.dumps(["PREFIX_LIST", "CE", "P"], separators=(",", ":")),
        fact={
            "kind": "prefix_list",
            "device": "CE",
            "name": "P",
            "afi_safi": "ipv4",
            "entries": [{"sequence": 5, "action": "PERMIT", "prefix": "10.10.10.0/24"}],
            "normalization_complete": True,
            "unsupported_features": [],
            "platform_version": "10.6.0",
        },
        coverage=Coverage(
            domain="CE/default/prefix-list:P",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=version,
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        source_config_digest=digest,
        capability="READ_DEVICE_CONFIG",
        source_span=ConfigPath(
            blocks=(), section="bgp", view="bgpd", line_start=1, line_end=1,
            raw_line_start=1, raw_line_end=1,
        ),
    )
    return (seq, pl)


def check_policy(
    records: tuple[EvidenceRecord, ...], *, expected: str = "DENY"
) -> PolicyCheckResult:
    return check_policy_evaluates_to(
        POLICY_SCOPE,
        PolicyEvaluatesToArgs.model_validate(
            {
                "policy_name": POLICY_NAME,
                "input_prefix": "10.10.10.0/24",
                "expected_action": expected,
            }
        ),
        EvidenceBundle(CASE_ID, records),
        POLICY_EVALUATION.model_copy(update={
            "semantics_profile_id": PROFILE.profile_id, "semantics_profile_digest": PROFILE.digest
        }),
        profile=PROFILE,
    )


def test_08_unsupported_route_map_semantics_is_unknown_not_deny() -> None:
    """`set community`、`goto` 之类的未建模动作会改变求值结果。

    快照里显式列出未支持子句时，求值必须整体放弃。若在这里回落到
    隐式 DENY，就会把"我们没实现这个动作"说成"策略确实拒绝了该前缀"。
    """
    result = check_policy(make_policy_records(unsupported=["route_map.set.community"]))

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.reason_code == "UNSUPPORTED_SEMANTICS"
    assert result.unresolved_reason is not None
    assert "Unsupported policy clauses" in result.unresolved_reason
    assert "route_map.set.community" in result.unresolved_reason
    # 关键：没有落到任何实际动作上，尤其是不能被读成 DENY。
    assert result.actual_action is None
    assert result.matched_sequence is None

    # 对照：同一份快照去掉未支持子句后确实求值为 DENY。
    # 这说明上面的 UNKNOWN 来自"语义未建模"，而不是快照本身不可用。
    baseline = check_policy(make_policy_records(unsupported=[]))
    assert baseline.predicate_truth is TruthValue.TRUE
    assert baseline.actual_action == "DENY"


# --------------------------------------------------------------------------- #
# 9. 存在 DENY 规则，但策略未绑定 → 配置条目 Claim 可以 TRUE，
#    整体根因不能自动 CONCLUDE
# --------------------------------------------------------------------------- #


def test_09_deny_entry_is_true_but_root_cause_is_not_concluded() -> None:
    """条目级事实与根因结论之间隔着一个未验证的前提：策略已绑定到会话。

    `check_policy_evaluates_to` 只回答"该策略对该前缀求值为何"，
    绑定关系是另一条独立 Claim。因此即便这里 TRUE 且命中 deny 条目，
    也不能自动汇总成"导出被压制"的根因。
    """
    result = check_policy(make_policy_records(unsupported=[]))

    # 条目级：策略对该前缀确实求值为 DENY，且命中第 5 条规则。
    assert result.predicate_truth is TruthValue.TRUE
    assert result.actual_action == "DENY"
    assert result.matched_sequence == 5

    # 根因级：策略快照/绑定尚未取证，需求计划仍留缺口。
    resolver = EvidenceRequirementResolver(CapabilityRegistry([]))
    claim = AtomicClaim(
        predicate=PredicateName.POLICY_EVALUATES_TO,
        subject=ObjectRef(
            object_type=ObjectType.ROUTING_POLICY,
            identity={
                "device": "CE",
                "vrf": "default",
                "afi_safi": "ipv4",
                "stage": "bgp_import",
                "policy_name": POLICY_NAME,
            },
        ),
        args={
            "policy_name": POLICY_NAME,
            "input_prefix": "10.10.10.0/24",
            "expected_action": "DENY",
        },
        scope=ClaimScope(device="CE"),
    )
    plan = resolver.resolve(claim, POLICY_EVALUATION, case_id=CASE_ID, evidence=())

    assert plan.missing_needs, "缺少完整快照时必须留下待补需求"
    assert plan.unmet_needs, "未满足条件不得被视为已达成"
    assert plan.unresolved_reason is not None
    assert plan.unresolved_reason.startswith("MISSING_POLICY_SNAPSHOT")


# --------------------------------------------------------------------------- #
# 10. 同一 Observation 派生的两个 EvidenceSpan 不被当作独立取证次数
# --------------------------------------------------------------------------- #


def test_10_two_spans_from_one_observation_are_one_sampling() -> None:
    """一次回显可以被切成多个片段，但它们仍是同一次物理采样。

    两次独立印证要求两个不同的 `observation_id`；按 `evidence_id` 计数
    会把一次读取的多个片段误读成"多方交叉验证"。
    """
    observation_id = "obs-single-read"
    span_a = route_record(
        evidence_id="ev:span-a",
        present=True,
        completeness=CoverageCompleteness.PARTIAL,
        observation_id=observation_id,
    )
    span_b = route_record(
        evidence_id="ev:span-b",
        present=True,
        completeness=CoverageCompleteness.PARTIAL,
        observation_id=observation_id,
    )

    ledger = InMemoryEvidenceLedger()
    ledger.append_once(span_a)
    ledger.append_once(span_b)
    stored = ledger.find(CASE_ID, PROOF)

    # 两条 span 都会被保留，身份不同。
    assert len(stored) == 2
    # 但独立取证次数只有 1：按源观测去重。
    assert source_observation_ids(stored) == frozenset({observation_id})

    # Checker 的正向引用数不是"独立印证次数"，两者不能互相替代。
    result = run_exists(stored)
    assert result.predicate_truth is TruthValue.TRUE
    assert result.positive_evidence_refs == ("ev:span-a",)
    assert result.evidence_reasons == {"ev:span-b": "CHECKER.ALTERNATIVE_PROOF_NOT_SELECTED"}
    assert len(source_observation_ids(stored)) == 1
