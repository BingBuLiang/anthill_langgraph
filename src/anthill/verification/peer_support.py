r"""单条证据对 `EQUALS(BGP_PEER, attribute)` 的支撑分类。

**与 `route_support` 的关键差别**

`EXISTS` 的负向证明要求“完全覆盖 + 闭域”，因为“没看到”本身不是“不存在”。
`EQUALS` 不是这样：只要**可信地观测到**目标属性等于另一个值，命题就已经为假，
不需要枚举、不需要闭域。反过来，属性缺失或观测失败仍然只能是 `UNKNOWN`。

\[
\operatorname{ProofFALSE}(x,a,v)=
\text{可信且适用的观测证明 } a(x)=v',\ v'\ne v
\]

\[
\operatorname{ProofFALSE}_{\mathrm{EXISTS}}(x)=
\text{目标域完整覆盖}\land\text{可证明目标缺失}
\]

两者不是同一种证明义务，所以本模块**不**调用 `can_prove_absence`。

**三类结果，不能压成两个**

| 结果 | 含义 | 调用方应做什么 |
| --- | --- | --- |
| `NOT_APPLICABLE` | 不是同一 Case / 同一 Peer / 同一版本 / 同一来源 | 计入排除集 |
| `ATTRIBUTE_UNOBSERVED` | 证据适用，但目标属性缺失或形状不符 | 计入缺口，不得推出任何真值 |
| `OBSERVED` | 目标属性有可信取值 | 交给 Checker 比较 |
"""

from collections.abc import Set
from dataclasses import dataclass
from enum import StrEnum

from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import assess_applicability_detail
from anthill.verification.args import EqualsArgs, InSetArgs
from anthill.verification.facts import PEER_EQUALS_ATTRIBUTES, peer_attribute_snapshot
from anthill.verification.objects import BgpPeerIdentity


class PeerAttributeSupport(StrEnum):
    r"""一条证据相对“目标 Peer 的目标属性”的支撑分类（三值，不合并）。"""

    NOT_APPLICABLE = "NOT_APPLICABLE"
    ATTRIBUTE_UNOBSERVED = "ATTRIBUTE_UNOBSERVED"
    OBSERVED = "OBSERVED"


@dataclass(frozen=True, slots=True)
class PeerAttributeReading:
    r"""一次属性读取的结果。

    Attributes:
        support: 三值分类；只有 `OBSERVED` 携带取值。
        value: 规范化后的属性取值；`None` 不表示“属性为空”，而是“没有可信取值”。
    """

    support: PeerAttributeSupport
    value: str | None = None
    reason_code: str | None = None


def read_peer_attribute(
    record: EvidenceRecord,
    subject: BgpPeerIdentity,
    attribute: str,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    parser_versions: Set[str] | None,
) -> PeerAttributeReading:
    r"""判断一条证据能否读出目标 Peer 的指定属性。

    **过滤顺序（先命题对齐，再版本适用性）**

    1. **来源**：只有运行状态观测能裁决会话状态；配置推导或意图推断都不行。
    2. **属性契约**：本轮只有 `PEER_EQUALS_ATTRIBUTES` 中的属性可裁决。
       能保存进 `fact`，不等于能用于断言。
    3. **域对齐**：`coverage.domain` 必须等于目标的五段单 Peer 域。
       四段邻居清单域因此天然不适用——一次枚举观测不能回答“这个邻居现在什么状态”。
    4. **事实形状**：`fact` 必须能被 `BgpPeerFact` 严格解释；多键、缺键、值域不符
       都落到 `ATTRIBUTE_UNOBSERVED`，不猜。
    5. **身份复核**：事实里报告的 Peer 必须就是目标 Peer。域相同但事实写着别的
       地址时，宁可不用这条证据。
    6. **时空与版本适用性**：Case、主体、目标时间、Epoch、parser 与语义模型版本
       必须兼容；任一未声明都算不适用（“未知”不等于“与任意版本兼容”）。

    Args:
        record: 待分类的证据记录。
        subject: 已校验的 BGP Peer 身份。
        attribute: 目标属性名（如 `session_state`）。
        evaluation: 本次验证上下文 $\chi$。
        case_id: 当前 Case 标识，用于拒绝跨 Case 复用。
        parser_versions: 允许复用的 parser 版本集合；
            `None` 表示调用方显式声明不施加该维度约束，空集表示排除全部。

    Returns:
        `PeerAttributeReading`；只有 `OBSERVED` 才带有可用于裁决的取值。
    """
    domain = subject.domain
    _, reason = assess_applicability_detail(
        record, evaluation, case_id=case_id, subject_key=domain
    )
    if (reason is None and parser_versions is not None
            and record.parser_version not in parser_versions):
        reason = "APPLICABILITY.PARSER_UNSUPPORTED"
    if reason is None and record.origin is not EvidenceOrigin.OBSERVED_STATE:
        reason = "CHECKER.ORIGIN_NOT_SUPPORTED"
    if reason is None and record.coverage.domain != domain:
        reason = "CHECKER.SCOPE_MISMATCH"
    if reason is None and attribute not in PEER_EQUALS_ATTRIBUTES:
        reason = "CHECKER.UNSUPPORTED_SEMANTIC_FEATURE"
    if reason is not None:
        return PeerAttributeReading(PeerAttributeSupport.NOT_APPLICABLE, reason_code=reason)

    fact = peer_attribute_snapshot(record.fact)
    if fact is None:
        return PeerAttributeReading(
            PeerAttributeSupport.ATTRIBUTE_UNOBSERVED, reason_code="CHECKER.UNSUPPORTED_FACT_SHAPE"
        )
    if fact.peer != subject.peer:
        return PeerAttributeReading(
            PeerAttributeSupport.NOT_APPLICABLE, reason_code="CHECKER.OBJECT_IDENTITY_MISMATCH"
        )
    return PeerAttributeReading(PeerAttributeSupport.OBSERVED, fact.session_state.value)


def peer_predicate_support(
    record: EvidenceRecord, subject: BgpPeerIdentity, args: EqualsArgs | InSetArgs,
    evaluation: EvaluationContext, *, case_id: str, parser_versions: Set[str],
) -> tuple[bool | None, str | None]:
    reading = read_peer_attribute(
        record, subject, args.attribute, evaluation,
        case_id=case_id, parser_versions=parser_versions,
    )
    if reading.support is not PeerAttributeSupport.OBSERVED:
        return None, reading.reason_code
    if isinstance(args, EqualsArgs):
        return reading.value == args.expected, None
    return reading.value in args.expected_values, None
