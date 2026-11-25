r"""P2-4：DEFAULT_DERIVED 的六条前置、诚实推迟与“不与显式配置混同”。

**为什么本层不产出 `DEFAULT_DERIVED`**

“某个字段实际上等于缺省/推导值”是一个**强命题**，需要设备版本已知、配置模式已知、
可信默认行为模型、确定性推导规则、负向前提已闭合、显式标注来源六条前置**同时**成立
（见 `contracts/enums.py` 的 `DEFAULT_DERIVED` 文档）。当前 src 内没有任何可信默认
行为模型，配置读取的负向证明恒为 `OPEN_WORLD`（“没看到某行”不能证明“未配置”），
因此本层**主动不产出** `DEFAULT_DERIVED`——缺省推导被如实推迟到 2-c 配置语义切片
+ 可信默认模型装配之后，而不是用“缺失即默认”蒙混。

**本组用例钉住三条不变量**

1. **无生产者**：`DeviceConfigCapability` 只对真实配置片段签发 `EXPLICIT_CONFIG`，
   任何草稿的 `origin` 都不得是 `DEFAULT_DERIVED`；没有可识别语义对象的观测
   产出**零证据**，绝不凭空造一条“默认值”证据。
2. **不混同**：策略检查器只把 `EXPLICIT_CONFIG` 当作配置闭包；即便给它一条
   伪造的 `DEFAULT_DERIVED` 记录，也不会被当成显式配置——结果是无决策（UNKNOWN），
   不是拿缺省当配置下结论。
3. **OPEN_WORLD 缺席不能触发默认**：完全闭包的显式配置缺失时，`predicate_truth`
   保持 `UNKNOWN`，绝不因为“没读到”就判 FALSE 或推导默认行为。
"""

from datetime import UTC, datetime
from pathlib import Path

from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import (
    READ_DEVICE_CONFIG,
    DeviceConfigCapability,
)
from anthill.network.frr import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    compile_read,
    parse_read,
)
from anthill.verification.args import PolicyEvaluatesToArgs
from anthill.verification.checkers.core import EvidenceBundle
from anthill.verification.checkers.policy import (
    POLICY_MODEL_VERSION,
    PolicyScope,
    check_policy_evaluates_to,
)
from anthill.verification.semantics import SemanticsProfile

TIME = datetime(2026, 11, 22, tzinfo=UTC)
SCOPE = PolicyScope(device="CE", vrf="default", afi_safi="ipv4", stage="bgp_import")
POLICY = "FROM-ISP"
CONFIG_DIGEST = "sha256:" + "a" * 64
EVALUATION = EvaluationContext(
    config_epoch="C1", state_epoch="S1", checker_model_version=POLICY_MODEL_VERSION
)
PROFILE = SemanticsProfile.from_yaml(
    Path(__file__).resolve().parents[2]
    / "config/semantics/frr_bgp_import_prefix_exact_v1.yaml"
).model_copy(update={"platform_versions": ("8.4_git",)})


def _config_request() -> ReadRequest:
    return ReadRequest(
        request_id="req-cfg",
        case_id="case-p2-4",
        device="CE",
        operation=READ_DEVICE_CONFIG,
        scope=ReadScope(),
        args={"section": "bgp"},
    )


# 含 route-map / prefix-list 语义对象的真实形状配置回显。
_RAW_WITH_OBJECTS = (
    b"Building configuration...\n\n"
    b"Current configuration:\n"
    b"!\n"
    b"frr version 8.4_git\n"
    b"hostname ce\n"
    b"!\n"
    b"router bgp 65010\n"
    b" bgp router-id 192.0.2.5\n"
    b" neighbor 192.0.2.6 remote-as 65020\n"
    b" !\n"
    b" address-family ipv4 unicast\n"
    b"  network 192.0.2.0/30\n"
    b"  neighbor 192.0.2.6 route-map FROM-ISP in\n"
    b" exit-address-family\n"
    b"exit\n"
    b"!\n"
    b"ip prefix-list P seq 5 permit 10.10.10.0/24\n"
    b"!\n"
    b"route-map FROM-ISP deny 5\n"
    b" match ip address prefix-list P\n"
    b"exit\n"
    b"!\n"
    b"end\n"
)

# 只有 banner / 主机名，没有任何可识别语义对象：专门用于“缺席不得造默认”钉死。
_RAW_WITHOUT_OBJECTS = (
    b"Building configuration...\n\n"
    b"Current configuration:\n"
    b"!\n"
    b"frr version 8.4_git\n"
    b"hostname ce\n"
    b"!\n"
    b"end\n"
)


# --------------------------------------------------------------------------- #
# 1. 无生产者：DeviceConfigCapability 只签发 EXPLICIT_CONFIG
# --------------------------------------------------------------------------- #


def test_device_config_never_emits_default_derived() -> None:
    """有语义对象时全部草稿 origin 恒为 EXPLICIT_CONFIG，绝不混入 DEFAULT_DERIVED。"""
    cap = DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )
    payload = parse_read(compile_read(_config_request()), _RAW_WITH_OBJECTS)

    result = cap.interpret_payload(_config_request(), payload)

    assert result.evidence, "fixture must produce at least one config evidence draft"
    assert all(draft.origin is EvidenceOrigin.EXPLICIT_CONFIG for draft in result.evidence)
    assert all(
        draft.origin is not EvidenceOrigin.DEFAULT_DERIVED for draft in result.evidence
    )


def test_absent_semantic_object_yields_no_evidence_not_a_default() -> None:
    """配置里没有可识别语义对象时产出**零证据**：缺席不会凭空造 DEFAULT_DERIVED。"""
    cap = DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )
    payload = parse_read(compile_read(_config_request()), _RAW_WITHOUT_OBJECTS)

    result = cap.interpret_payload(_config_request(), payload)

    # status/coverage 保留（观测本身成功），但没有任何“默认值”证据草稿。
    assert result.evidence == ()
    assert result.coverage is not None
    assert not any(
        draft.origin is EvidenceOrigin.DEFAULT_DERIVED for draft in result.evidence
    )


# --------------------------------------------------------------------------- #
# 2. 不混同：DEFAULT_DERIVED 不被策略检查器当作显式配置
# --------------------------------------------------------------------------- #


def _route_map_record(*, origin: EvidenceOrigin, evidence_id: str) -> EvidenceRecord:
    fact = {
        "kind": "route_map_sequence",
        "device": "CE",
        "route_map": POLICY,
        "sequence": 5,
        "action": "DENY",
        "match": {"kind": "PREFIX_LIST_REF", "name": "P"},
        "vrf": "default",
        "afi_safi": "ipv4",
        "stage": "bgp_import",
        "normalization_complete": True,
        "unsupported_features": [],
        "platform_version": "8.4_git",
    }
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id="obs:config:1",
        case_id="case-p2-4",
        subject_key=SCOPE.subject_key(POLICY),
        fact=fact,
        coverage=Coverage(
            domain=SCOPE.subject_key(POLICY) + "/sequence:5",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=origin,
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        source_config_digest=CONFIG_DIGEST,
    )


def test_policy_checker_rejects_default_derived_as_config() -> None:
    """即便塞进一条伪造的 DEFAULT_DERIVED 记录，也不会被当成显式配置下结论。"""
    forged = _route_map_record(
        origin=EvidenceOrigin.DEFAULT_DERIVED, evidence_id="ev:derived-forged"
    )

    result = check_policy_evaluates_to(
        SCOPE,
        PolicyEvaluatesToArgs.model_validate(
            {"policy_name": POLICY, "input_prefix": "10.10.10.0/24", "expected_action": "DENY"}
        ),
        EvidenceBundle("case-p2-4", (forged,)),
        EVALUATION.model_copy(update={
            "semantics_profile_id": PROFILE.profile_id, "semantics_profile_digest": PROFILE.digest
        }),
        profile=PROFILE,
    )

    # 不拿缺省当配置：无决策（UNKNOWN），绝不以伪造记录为据判 FALSE/TRUE。
    assert result.predicate_truth is TruthValue.UNKNOWN


def test_absent_explicit_config_stays_unknown_not_false() -> None:
    """显式配置闭包缺失（OPEN_WORLD）→ UNKNOWN，绝不因为“没读到”判 FALSE。"""
    result = check_policy_evaluates_to(
        SCOPE,
        PolicyEvaluatesToArgs.model_validate(
            {"policy_name": POLICY, "input_prefix": "10.10.10.0/24", "expected_action": "DENY"}
        ),
        EvidenceBundle("case-p2-4", ()),
        EVALUATION.model_copy(update={
            "semantics_profile_id": PROFILE.profile_id, "semantics_profile_digest": PROFILE.digest
        }),
        profile=PROFILE,
    )

    assert result.predicate_truth is TruthValue.UNKNOWN


# --------------------------------------------------------------------------- #
# 3. Phase 5 决策记录：真实 FRR 缺省（route-map 隐式拒绝）的切片显式 DEFERRED
# --------------------------------------------------------------------------- #
def test_default_derived_slice_is_explicitly_deferred_closed_world_unmet() -> None:
    """真实 FRR 缺省候选不能签发 DEFAULT_DERIVED——第 5 条前置结构性不可证。

    候选缺省：FRR/BGP 的 **route-map 隐式拒绝**（某条 route-map 的所有 sequence
    都不匹配输入时，按受信语义模型落到 `default_action=DENY`，见
    `frr_bgp_import_prefix_exact_v1.yaml` 与 `policy._evaluate`）。

    六条前置中拦路的正是**第 5 条（负向前提闭合）**：`DeviceConfigCapability` 的
    `negative_proof` 是 ClassVar 恒为 `OPEN_WORLD`（结构性不可配，见 Step 2-a 设计
    “不为配置读取声明 CLOSED_WORLD”），因此即便一次 `COMPLETE` 的全量配置读，产出
    的每条证据草稿与整体覆盖的负向证明仍是 `OPEN_WORLD`——“没匹配到某条 sequence”
    **不能**证明“不存在那条 sequence”，也就不能据此触发缺省推导。

    故 Phase 5 结论为**显式 DEFERRED**：不新增任何 `DEFAULT_DERIVED` 生产者；
    真实缺省由消费侧受信语义模型兑现（不需要也不允许把“配置缺失”误写成缺省证据），
    直到有可信缺省行为模型 + 确定性规则 + `COMPLETE∧CLOSED_WORLD` 全部同时成立。
    本用例机器钉住其中结构性的一条，防止未来靠“完整性替换闭域”静默降级。
    """
    cap = DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )
    # 结构性拦路虎：负向证明恒为 OPEN_WORLD，且是不可配置的 ClassVar。
    assert cap.negative_proof is NegativeProofStatus.OPEN_WORLD

    payload = parse_read(compile_read(_config_request()), _RAW_WITH_OBJECTS)
    result = cap.interpret_payload(_config_request(), payload)

    # 即便全量 COMPLETE 读，证据草稿与整体覆盖的负向证明仍是 OPEN_WORLD
    # （完整性 ≠ 闭域；“完整看到配置”不赋予“证明不存在”的能力）。
    assert result.coverage.completeness is CoverageCompleteness.COMPLETE
    assert result.coverage.negative_proof is NegativeProofStatus.OPEN_WORLD
    assert all(
        draft.coverage.negative_proof is NegativeProofStatus.OPEN_WORLD
        for draft in result.evidence
    )
    assert result.evidence, "fixture must produce at least one config evidence draft"
    assert all(draft.origin is EvidenceOrigin.EXPLICIT_CONFIG for draft in result.evidence)
    assert not any(
        draft.origin is EvidenceOrigin.DEFAULT_DERIVED for draft in result.evidence
    )
