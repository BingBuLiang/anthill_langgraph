r"""L3 证据事实 Schema：能被**解析**的属性，与现在能被**检验**的属性分开。

**为什么需要这一层**

L2 能力把设备回显规范化成 `EvidenceRecord.fact`（一个开放字典）。字典便于跨协议
扩展，但它回答不了两个问题：

1. 这条事实的字段名与值域是否已经被契约固定？（否则 Checker 只能靠 `fact.get()`
   猜键，拼错就静默变成“没有观测到”）
2. 这个属性现在是否真的进入断言属性域？（能存下来不等于能用于 `EQUALS`）

本模块用严格模型回答第 1 个问题，用显式白名单回答第 2 个问题。**两者不是一回事**：
`BgpPeerFact` 里出现 `remote_as`，只表示“设备报告了这个 AS 号、我们保存了它”，
不表示 `EQUALS(BGP_PEER.remote_as, 65001)` 现在可以裁决——那是属性域
（`AttributeDomain`）的事，本轮只把 `session_state` 纳入。

**当前范围**

只有 `BgpPeerFact`。后续 `INTERFACE` 的运行状态、`VRRP_INSTANCE` 的状态都应当
按同一模式增加事实模型与白名单，而不是各写一套 `EQUALS` 判定。
"""

from collections.abc import Mapping
from typing import Any

from pydantic import Field, IPvAnyAddress

from anthill.contracts.base import StrictModel
from anthill.verification.objects import BgpSessionState


class BgpPeerFact(StrictModel):
    r"""单邻居会话状态的规范化事实（`READ_BGP_PEER` 的解释产物）。

    \[
    \phi=(p,s,a_r,a_l,r),\qquad
    s\in\mathcal S_{\mathrm{FSM}},\quad
    a_r,a_l\in\mathbb N^{+}\cup\{\bot\},\quad
    r\in\Sigma^{+}\cup\{\bot\}.
    \]

    **字段语义与缺失语义**

    | 字段 | 来源 | 缺失（`None`）表示 | 本轮参与 `EQUALS` |
    | --- | --- | --- | --- |
    | `peer` | 回显的邻居身份 | 不允许缺失 | 否（身份，不是属性） |
    | `session_state` | 回显的 `bgpState` | 不允许缺失 | **是** |
    | `remote_as` | 回显的对端 AS | 设备未报告 | 否 |
    | `local_as` | 回显的本地 AS | 设备未报告 | 否 |
    | `last_reset_reason` | 回显的重置原因 | 设备未报告 | 否 |

    两个“缺失”必须区分清楚：

    - `session_state` 缺失意味着**这次观测不能形成状态事实**，应当在 L2 就
      返回 `INCOMPLETE` 且不产出证据；把缺失补成 `Idle` 等于凭空断言。
    - `remote_as` 等缺失只是“没报告”。它们不参与本轮裁决，因此既不能当作
      与期望值不等，也不能当作空值。

    **为什么 `peer` 用地址类型而不是裸字符串**

    身份比较会贯穿 L1/L2/L3：请求、回显、Claim 身份三处都必须认同一个写法。
    用 `IPvAnyAddress` 在入口处就归一（拒绝 `a.b.c.d/32`），比在 Checker 里
    比较两个可能格式不同的字符串安全。

    **`Deleted` 不属于本模型**

    `session_state` 的值域是 RFC 4271 有限状态机。设备可能短暂报告
    `Deleted`（见 `anthill.contracts.enums.BgpPeerState`），它表示“邻居正在消失”，
    不是 FSM 状态。把它塞进断言属性域，会让“正在删除”变成一个可以断言的目标值。
    """

    peer: IPvAnyAddress
    session_state: BgpSessionState
    remote_as: int | None = Field(default=None, gt=0, lt=2**32)
    local_as: int | None = Field(default=None, gt=0, lt=2**32)
    last_reset_reason: str | None = Field(default=None, min_length=1)


#: 本轮 `EQUALS(BGP_PEER, ...)` **真正能检验**的属性名集合。
#:
#: 这份白名单与 `BgpPeerFact` 的字段集合刻意不一致：事实能保存某个属性，
#: 不等于 Checker 能裁决它。`remote_as` / `local_as` 是整数属性，需要
#: `AttributeDomain` 提供“期望值也是整数、比较语义是数值相等”的契约；
#: `last_reset_reason` 是设备自由文本，既不稳定也不可枚举，不适合做等值断言。
#: 在那些属性域落地之前，它们只作为诊断上下文存在。
PEER_EQUALS_ATTRIBUTES: frozenset[str] = frozenset({"session_state"})


def peer_attribute_snapshot(fact: Mapping[str, Any]) -> BgpPeerFact | None:
    r"""把一条证据的 `fact` 解析成 `BgpPeerFact`；形状不符时返回 `None`。

    返回 `None` 不是“属性为空”，而是“这条事实不能被本模型解释”。调用方应把它
    当作**不可用证据**（排除），而不是当作“观察到了 `None`”。

    Args:
        fact: `EvidenceRecord.fact` 的原始字典。

    Returns:
        通过严格校验的事实模型；缺键、多余键或值域不符时为 `None`。
    """
    try:
        return BgpPeerFact.model_validate(dict(fact))
    except ValueError:
        return None
