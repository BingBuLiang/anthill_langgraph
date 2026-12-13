from typing import Any, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel

READ_CLI = "READ_CLI"
STATIC_REPLAY_CONFIGURATION = "static_replay_configuration"
BGP_PRE_POLICY_TABLE = "adj_rib_in_pre_policy"


def bgp_route_selection(table: str) -> Literal["selected", "any"]:
    """Map the route view to the selection semantics supported by its evidence."""
    return "any" if table == BGP_PRE_POLICY_TABLE else "selected"


class ReadScope(StrictModel):
    r"""只读查询的协议与表作用域。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间；
    - $\bot$ 表示该维度未声明或未知。

    一个读取作用域是三元组

    \[
    \sigma=(v,\alpha,\theta)
    \in
    (\Sigma\cup\{\bot\})^{3},
    \]

    其中：

    - $v$ 是 VRF 标识；
    - $\alpha$ 是 AFI/SAFI；
    - $\theta$ 是表种类（如 Loc-RIB、Adj-RIB-In 等）。

    **关键语义：$\bot$ 不是通配符**

    \[
    \sigma(f)=\bot
    \;\not\Rightarrow\;
    \text{字段 }f\text{ 可以匹配任意值}.
    \]

    `None` 只表示当前请求没有声明该维度，不能解释为“所有 VRF”
    或“所有表”。若操作必须限定某个维度，Capability Registry 应拒绝
    缺少该维度的请求，而不是由 Gateway 猜测默认值。

    **当前实现边界**

    本类只校验字段类型。以下约束不在模型内：

    - VRF、AFI/SAFI、表种类的合法值域；
    - 作用域与设备平台、Operation Schema 的兼容性；
    - 否定式查询所需的 Coverage 与闭域条件。

    Attributes:
        vrf: VRF 标识 $v$；`None` 表示未指定/未知。
        afi_safi: AFI/SAFI $\alpha$；`None` 表示未指定/未知。
        table: 表种类 $\theta$；`None` 表示未指定/未知。
    """

    vrf: str | None = None
    afi_safi: str | None = None
    table: str | None = None


class ReadRequest(StrictModel):
    """只读查询意图。执行前仍须检查设备、操作、参数和授权范围。"""

    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    scope: ReadScope = Field(default_factory=ReadScope)
    args: dict[str, Any] = Field(default_factory=dict)
    initiator: str | None = Field(default=None, min_length=1)
    proposer: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)
