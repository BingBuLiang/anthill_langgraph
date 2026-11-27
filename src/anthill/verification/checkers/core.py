r"""基于受信、适用证据的 Core 谓词 Checker（L3 Checker Catalog，$\mathcal K_{chk}$）。

本模块实现设计文档 4.5 节 Verifier 的**第五步（Checker Evaluation）**：
把一组已经过 L2 解释、并由 Ledger 收敛的证据，转换为单个原子谓词的可信局部判定。

**为什么 Checker 不能自己取数**

Checker 只消费 `EvidenceBundle` 中既有记录，不通过设备网关发起新查询。
新的网络观测必须走 Verifier Subagent 与 Gateway（设计文档 4.6）。
这条边界保证 Checker 是**纯函数式判定**：同样的证据与上下文必然给出同样的结果，
从而使 Finding 可复现、可审计、可回归测试。

**为什么不能直接写成 `if found: TRUE else: FALSE`**

“没查到”只有在**完全覆盖 + 闭域语义 + 适用版本**同时成立时才等价于“不存在”。
把缺失直接映射为 `FALSE`，就是把网络设备的分页、权限、解析缺陷
静默转写成一条确定的事实断言，是本章要防的核心错误。
本模块因此区分**正向见证**与**负向缺失证明**两条不对称路径，
并在两者都不成立时返回带原因的 `UNKNOWN`，而不是猜测。

**当前实现范围**

- `EXISTS`（目标：BGP Loc-RIB 精确前缀存在性），只支持
  `ROUTE_SELECTION_CONTRACTS` 声明的 selection 语义；
- `EQUALS`（目标：BGP Peer 的 `session_state`），本轮只覆盖单对象属性型谓词，
  只有 `PEER_EQUALS_ATTRIBUTES` 里的属性可裁决。

其余谓词（`POLICY_EVALUATES_TO` 等）由后续 Checker 实现。

**两种谓词的证明结构不同，不能互相套用**

`EXISTS` 的负向证明是“完全覆盖 + 闭域下确认缺失”；`EQUALS` 的负向证明是
“可信观测到另一个取值”。把后者写成前者会要求一次根本不必要的全表枚举；
把前者写成后者则会把“没查到”误判成“不存在”。`check_equals` 因此不调用
`can_prove_absence`，也不接受任何闭域参数。
"""

from collections.abc import Callable, Set
from dataclasses import dataclass, field

from anthill.contracts.enums import TruthValue
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import EvidenceApplicability, assess_joint_applicability
from anthill.verification.args import (
    CompareArgs,
    EqualsArgs,
    ExistsArgs,
    InSetArgs,
    PredicateArgs,
    RelationExistsArgs,
)
from anthill.verification.extended_support import binding_support, compare_priority_support
from anthill.verification.objects import (
    BgpPeerIdentity,
    BgpRouteIdentity,
    IpRouteIdentity,
    ObjectIdentity,
    VrrpInstanceIdentity,
)
from anthill.verification.peer_support import peer_predicate_support
from anthill.verification.route_support import ip_route_support_detail, route_support_detail
from anthill.verification.truth import truth_from_support


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    r"""一次 Checker 调用可用的证据集合（$R\subseteq\mathcal E_t$ 的受控切片）。

    **形式化定义**

    设 $\mathcal I_E$ 为 Evidence 标识符空间，$\mathcal I_C$ 为 Case 标识符空间，
    $\mathcal P_{\mathrm{fin}}(\cdot)$ 表示有限子集，则

    \[
    B=(c,R)\in\mathcal I_C\times\mathcal P_{\mathrm{fin}}(\mathcal E_t),
    \]

    其中：

    - $c$ 是本次判定所属的 Case 身份；
    - $R$ 是调用时刻**已经**被 Ledger 接受、且被认为与本次检查相关的证据记录集合。

    **不变量与语义**

    1. **切片而不是全库**：$R$ 是调用方按 Case、主体与相关性筛出的切片，
       不是证据库全量。切片的取舍由 Runtime/Evidence Preparation 负责，
       不属于 Checker 的判定语义。
    2. **成员仍须逐一过滤**：进入 $R$ 只表示“被考虑”，
       不表示“适用”。是否真正参与判定由 `route_support` 的
       命题对齐与版本适用性检查逐条裁决。
    3. **不可变**：`frozen=True` 保证 Checker 不会回写证据集合；
       判定过程只读，不产生新 Evidence。
    4. **Case 一致性的实际校验点在别处**：本对象只携带 `case_id`，
       跨 Case 记录的拒绝由 `assess_applicability` 用该值完成，
       本对象自身不做集合级校验。

    **特别不能混同的事**

    - `EvidenceBundle` 不是 `VerificationFinding`：前者是输入材料，后者是判定结果。
    - `records` 非空不代表证据充分；空也不代表“系统中没有证据”，
      只代表本次调用没有可考虑的材料。
    - `case_id` 不是 `claim_id`，也不是 `finding_id`；
      一个 Case 可以包含多个 Claim 与多份 Finding。

    Attributes:
        case_id: 本次判定所属的诊断 Case 身份 $c$，必须非空。
        records: 可考虑的证据记录切片 $R$；默认空元组。
    """

    case_id: str
    records: tuple[EvidenceRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class CheckerOutcome:
    """Predicate truth and the evidence supporting or excluded from the check."""

    predicate_truth: TruthValue
    positive_evidence_refs: tuple[str, ...] = ()
    negative_evidence_refs: tuple[str, ...] = ()
    excluded_evidence_refs: tuple[str, ...] = ()
    unresolved_reason: str | None = None
    missing_facts: tuple[str, ...] = ()
    reason_code: str | None = None
    # Per-observation disposition. Directions apply to the complete proof, not each dependency.
    evidence_reasons: dict[str, str] = field(default_factory=dict)


def check_exists(
    subject: BgpRouteIdentity,
    args: ExistsArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
) -> CheckerOutcome:
    """Use one exact witness or one closed-world absence as a sufficient proof."""
    return check_single_record(
        evidence, evaluation,
        lambda record: route_support_detail(
            record, subject, args, evaluation,
            case_id=evidence.case_id, parser_versions=parser_versions,
        ),
        "No applicable route witness or complete closed-world absence proof.",
    )


def check_ip_route_exists(
    subject: IpRouteIdentity,
    args: ExistsArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
) -> CheckerOutcome:
    """IP RIB/FIB existence: one witness, or one closed-world absence.

    `EXISTS(IP_ROUTE)` 与 `EXISTS(BGP_ROUTE)` 共用同一套单条记录证明契约，
    差别只在支撑判定换成 `ip_route_support_detail`（IP 身份、无 peer、
    无视图拆分，其余对齐/覆盖/闭域纪律完全一致）。
    """
    return check_single_record(
        evidence, evaluation,
        lambda record: ip_route_support_detail(
            record, subject, args, evaluation,
            case_id=evidence.case_id, parser_versions=parser_versions,
        ),
        "No applicable IP route witness or complete closed-world absence proof.",
    )


def check_equals(
    subject: BgpPeerIdentity,
    args: EqualsArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
) -> CheckerOutcome:
    """Compare each trusted observation to the claim's expected value."""
    return check_single_record(
        evidence, evaluation,
        lambda record: peer_predicate_support(
            record, subject, args, evaluation,
            case_id=evidence.case_id, parser_versions=parser_versions,
        ),
        f"No applicable peer session evidence observes {args.attribute}.",
    )


def single_record_support(
    record: EvidenceRecord, subject: ObjectIdentity, args: PredicateArgs,
    evaluation: EvaluationContext, *, case_id: str, parser_versions: Set[str],
) -> tuple[bool | None, str | None]:
    """Dispatch a single-record proof contract for checking and grounding."""
    if isinstance(subject, BgpPeerIdentity):
        if isinstance(args, (EqualsArgs, InSetArgs)):
            return peer_predicate_support(
                record, subject, args, evaluation, case_id=case_id, parser_versions=parser_versions,
            )
        if isinstance(args, RelationExistsArgs):
            return binding_support(
                record, subject, args, evaluation, case_id=case_id, parser_versions=parser_versions,
            )
    if isinstance(subject, BgpRouteIdentity) and isinstance(args, ExistsArgs):
        return route_support_detail(
            record, subject, args, evaluation, case_id=case_id, parser_versions=parser_versions,
        )
    if isinstance(subject, IpRouteIdentity) and isinstance(args, ExistsArgs):
        return ip_route_support_detail(
            record, subject, args, evaluation, case_id=case_id, parser_versions=parser_versions,
        )
    if isinstance(subject, VrrpInstanceIdentity) and isinstance(args, CompareArgs):
        return compare_priority_support(
            record, subject, args, evaluation, case_id=case_id, parser_versions=parser_versions,
        )
    return None, "CHECKER.NO_SINGLE_RECORD_PROOF_CONTRACT"


def check_single_record(
    evidence: EvidenceBundle, evaluation: EvaluationContext,
    classify: Callable[[EvidenceRecord], tuple[bool | None, str | None]],
    insufficiency: str,
) -> CheckerOutcome:
    positive: list[EvidenceRecord] = []
    negative: list[EvidenceRecord] = []
    reasons: dict[str, str] = {}
    for record in evidence.records:
        support, reason = classify(record)
        if support is not None:
            (positive if support else negative).append(record)
        elif reason is not None:
            reasons[record.evidence_id] = reason
    return _resolve_single_record_proofs(positive, negative, evaluation, reasons, insufficiency)


def _resolve_single_record_proofs(
    positive: list[EvidenceRecord],
    negative: list[EvidenceRecord],
    evaluation: EvaluationContext,
    reasons: dict[str, str],
    insufficiency: str,
) -> CheckerOutcome:
    """Select a stable sufficient proof, or one compatible pair of opposing proofs."""
    positive.sort(key=lambda record: record.evidence_id)
    negative.sort(key=lambda record: record.evidence_id)
    positive_refs = tuple(record.evidence_id for record in positive[:1])
    negative_refs = tuple(record.evidence_id for record in negative[:1])
    code = None
    detail = None
    pair = None
    if positive and negative:
        comparisons = [
            (left, right, assess_joint_applicability(left, right, evaluation=evaluation))
            for left in positive for right in negative
        ]
        pair = next(
            ((left, right) for left, right, result in comparisons
             if result is EvidenceApplicability.APPLICABLE), None,
        )
        if pair is None:
            positive_refs = negative_refs = ()
            code = (
                "JOINT_COMPATIBILITY_UNKNOWN"
                if any(result is EvidenceApplicability.UNKNOWN for _, _, result in comparisons)
                else "JOINT_COMPATIBILITY_CONFLICT"
            )
            detail = "Opposing proofs cannot be compared in a jointly applicable context."
    elif not positive and not negative:
        code = "PROOF_INSUFFICIENT"
        detail = insufficiency
    if positive and negative and pair is not None:
        positive_refs, negative_refs = (pair[0].evidence_id,), (pair[1].evidence_id,)
    selected = set(positive_refs + negative_refs)
    for record in positive + negative:
        if record.evidence_id not in selected:
            reasons[record.evidence_id] = (
                f"APPLICABILITY.{code}" if code else "CHECKER.ALTERNATIVE_PROOF_NOT_SELECTED"
            )
    return CheckerOutcome(
        truth_from_support(bool(positive_refs), bool(negative_refs)),
        positive_refs, negative_refs, tuple(sorted(reasons)),
        unresolved_reason=detail, reason_code=code, evidence_reasons=reasons,
    )
