r"""网络对象身份架构与作用域一致性校验（L3 Object Schema Registry）。

本模块实现了设计文档 4.3 节所述的 Object Schema Catalog（$\mathcal S_O$），
负责将未校验的原始字典对象引用（`ObjectRef`）转换为强类型的确定性网络对象身份（`ObjectIdentity`），
并严格校验 `ObjectRef` 与断言作用域 `ClaimScope` 之间的语义一致性与细化约束。
"""

import json
from collections.abc import Mapping
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, IPvAnyAddress, ValidationError, model_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import ObjectType, PrefixQuerySemantics
from anthill.contracts.errors import ContractViolation

type IPFamily = Literal["ipv4", "ipv6"]


def _require_name(value: object) -> str:
    r"""校验标识名称必须为无首尾空格的非空字符串。"""
    if isinstance(value, str) and value and value == value.strip():
        return value
    raise ValueError("name must be non-empty with no surrounding whitespace")


def _require_ip(value: object) -> object:
    r"""校验 IP 地址输入必须为无首尾空格的合法字符串或 IP 地址对象。"""
    if isinstance(value, (IPv4Address, IPv6Address)):
        return value
    if isinstance(value, str) and value and value == value.strip():
        return value
    raise ValueError("expected a valid IP address")


def _parse_decimal(value: object) -> int:
    r"""将十进制纯数字字符串或整数转换为合法整型值。"""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    if type(value) is int:
        return value
    raise ValueError("expected a decimal integer")


def _normalize_family(value: object) -> object:
    r"""将常见的地址族名称归一化为标准的 'ipv4' 或 'ipv6'。"""
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("ipv4_unicast", "ipv6_unicast"):
            return normalized[:4]
        return normalized
    return value


def _normalize_table(value: object) -> object:
    r"""将 Claim Scope 的表名称归一化（`adj-rib-in-pre-policy` → `adj_rib_in_pre_policy`）。

    与 `RouteView` 共用同一套别名规则。这一点是必需的：scope 里的
    `adj-rib-in-pre-policy` 若不被归一，就会与身份的 `adj_rib_in_pre_policy`
    比对失败，同一个视图会因为写法不同被误判成"scope 与身份冲突"。
    """
    return _normalize_route_view(value)


type IdentityName = Annotated[str, BeforeValidator(_require_name)]
r"""规范化的非空设备、VRF、接口或策略标识名称。"""

type IdentityNumber = Annotated[int, BeforeValidator(_parse_decimal)]
r"""规范化的整型数字标识（支持纯数字字符串与整数输入）。"""

type BgpFamily = Annotated[IPFamily, BeforeValidator(_normalize_family)]
r"""归一化后的 BGP 单播地址族（'ipv4' 或 'ipv6'）。"""

#: BGP 路由的可观测量视图。前四个是 RFC 4271 / RFC 9069 明确区分的表阶段：
#:
#: - `loc_rib`：本机已选择的路由（Loc-RIB），按前缀唯一，**不隶属于某个 Peer**；
#: - `adj_rib_out`：向某个 Peer 实际通告的集合，必须带 Peer；
#: - `adj_rib_in_pre_policy`：从某个 Peer 收到、尚未过入向策略的集合，必须带 Peer；
#: - `adj_rib_in_post_policy`：过完入向策略后被接纳的集合，必须带 Peer。
#:
#: 视图之间**不是同一个物理量**：`pre_policy` 通常依赖 inbound
#: soft-reconfiguration 才可读，`post_policy` 也不等于 Loc-RIB（后者还要经过
#: 最优路径选择）。因此视图进身份、进而进 `domain`，负向证明不会跨视图串味。
_ROUTE_VIEWS: tuple[str, ...] = (
    "loc_rib",
    "adj_rib_out",
    "adj_rib_in_pre_policy",
    "adj_rib_in_post_policy",
)


def _normalize_route_view(value: object) -> object:
    r"""归一化路由视图名称（`adj-rib-in-pre-policy` → `adj_rib_in_pre_policy`）。

    只把**已知视图**做大小写与连字符归一；未知字符串原样返回，交给 `Literal`
    拒绝。这样不会把拼错的视图悄悄折叠成合法值。
    """
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        if normalized in _ROUTE_VIEWS:
            return normalized
        return value.strip().lower()
    return value


type RouteView = Annotated[Literal[
    "loc_rib",
    "adj_rib_out",
    "adj_rib_in_pre_policy",
    "adj_rib_in_post_policy",
], BeforeValidator(_normalize_route_view)]
r"""归一化后的 BGP 路由视图（表阶段）。"""

#: IP 路由表种类：zebra 的 IP RIB（多协议汇聚最优路由）与 Linux 主路由表（FIB）。
#:
#: - `ip_rib`：`vtysh -d zebra -c "show ip route [<prefix>] json"` 可读；
#: - `fib`：`ip -j route show table main` 可读（Linux 转发平面，无逐邻居概念）。
#:
#: 两者都是本机最终结果视图，`IpRouteIdentity` 不为它们引入 Peer 选择子。
_IP_ROUTE_TABLES: tuple[str, ...] = ("ip_rib", "fib")


def _normalize_ip_route_table(value: object) -> object:
    r"""归一化 IP 路由表名（`ip-rib` → `ip_rib`）；未知字符串交给 `Literal` 拒绝。"""
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        if normalized in _IP_ROUTE_TABLES:
            return normalized
        return value.strip().lower()
    return value


type IpRouteTable = Annotated[Literal["ip_rib", "fib"], BeforeValidator(_normalize_ip_route_table)]
r"""归一化后的 IP 路由表种类。"""


class ObjectIdentity(StrictModel):
    r"""网络实体对象类型化身份的抽象基类。

    所有受管网络实体必须至少归属于一台明确的宿主设备（`device`）。
    不同实体类型在此基础上定义各自不可或缺的必需身份键集合。
    """

    device: IdentityName

    @classmethod
    def conditional_required_keys(cls, identity: Mapping[str, object]) -> frozenset[str]:
        r"""按**已给出的键**判断还需要哪些身份键；默认没有条件必需键。

        存在的理由：有些身份键只在特定取值下才必需。最典型的是 BGP 路由的
        `peer`——`loc_rib` 视图下它必须缺席（Loc-RIB 是最优路径选择结果，不隶属
        某个 Peer），而 `adj_rib_*` 视图下它必须给出，否则无法唯一指定"来自哪个
        邻居的路由"。

        把这种"条件必需"交给 Schema 自己是唯一可行的位置：`model_fields` 只能
        表达"永远必需"或"永远可选"，表达不了"当 table 为 X 时必需"。

        Args:
            identity: 原始身份映射（可能不完整）。

        Returns:
            在当前已给出的键之下仍然缺失的必需键集合。
        """
        return frozenset()


class DeviceIdentity(ObjectIdentity):
    r"""一台具体网络设备的确定性身份。

    \[
    \iota_{\mathrm{device}} = d \in \Sigma^{+}
    \]

    **设备不是接口**

    `DEVICE` 的身份键只有 `device`，它标识“这台设备”，**不**标识它的任何端口。
    接口必须用 `INTERFACE` 身份（`device` + 接口名）表达：

    \[
    \iota_{\mathrm{device}}\neq\iota_{\mathrm{interface}} .
    \]

    否则同一个 `ObjectType` 会同时承担两种身份语义：在 L1 里是“某台设备”，
    在 L3 Checker 里又变成“需要接口名的具体端口”。用户报告“CE 与 ISP 相连”时
    确实没有接口信息，正确的表达是设备级连接（`REPORTED_CONNECTIVITY`），
    而不是一个缺接口名的 `INTERFACE`。

    **它不证明什么**

    设备身份不说明设备上存在哪些接口、也不说明它与谁相连；设备级关系只能说明
    “某来源报告这两台设备之间存在某种连接”，不能升级成接口级物理链路。
    """


class InterfaceIdentity(ObjectIdentity):
    r"""某台设备上的一个具体接口。

    \[
    \iota_{\mathrm{interface}}=(d,n)
    \]

    其中 $d$ 是宿主设备、$n$ 是接口名（`name`）。**设备不是接口**，接口也**不是**
    “设备上的所有接口”：缺少 `name` 的 `INTERFACE` 是对象**选择器**，不是完整身份，
    不能用于宣称某个确定对象的结论。

    **为什么不接受“只有 device 的 INTERFACE”**

    设备级连接线索应写成 `DEVICE` 端点 + `REPORTED_CONNECTIVITY`；若把它写成缺接口名
    的 `INTERFACE`，同一个类型就会同时表示“某台设备”和“某个端口”。本 Schema 因此把
    `name` 设为必需；缺键由 `ObjectSchemaRegistry` 报 `IncompleteObjectIdentity`，
    让调用方走对象发现，而不是把模糊引用升级成具体对象。
    """

    name: IdentityName


class BgpRouteIdentity(ObjectIdentity):
    r"""某条 BGP 路由在**指定视图**中的确定性唯一身份。

    **形式化定义**

    设 BGP 路由条目身份为

    \[
    \iota_{\mathrm{route}} = (d, v, \alpha, \theta, \pi, \mathrm{prefix})
    \in \Sigma^{+} \times \Sigma^{+} \times \{\mathrm{ipv4}, \mathrm{ipv6}\}
    \times \Theta \times (\mathcal A_{\mathrm{ip}}\cup\{\bot\})
    \times \mathcal P_{\mathrm{prefix}},
    \]

    其中：

    - $d$ 为宿主设备名称（`device`）；
    - $v$ 为 VRF 实例名称（`vrf`）；
    - $\alpha$ 为路由单播地址族（`afi_safi`）；
    - $\theta$ 为路由视图（`table`，见 `RouteView`）；
    - $\pi$ 为 Peer 选择子（`peer`），**仅当视图是逐 Peer 的才存在**；
    - $\mathrm{prefix}$ 为严格对齐地址族且经过 CIDR 校验的路由网络前缀（`prefix`）。

    视图与 Peer 的约束是**条件必填**，不是可选装饰：

    | 视图 | `peer` | 理由 |
    | --- | --- | --- |
    | `loc_rib` | 必须为 `None` | Loc-RIB 是最优路径选择的结果，不隶属于某个 Peer |
    | `adj_rib_out` | **必须给出** | "向哪个 Peer 通告"是该视图的语义 |
    | `adj_rib_in_pre_policy` | **必须给出** | "从哪个 Peer 收到"是该视图的语义 |
    | `adj_rib_in_post_policy` | **必须给出** | 同上；受理结果是逐 Peer 计算的 |

    这三条不是格式洁癖。缺 Peer 时
    `CE + vrf + afi_safi + adj_rib_in_pre_policy + prefix` 无法唯一指定
    "来自哪个邻居的路由"，多 Peer 场景下会把不同来源的证据混进同一个覆盖域，
    负向证明因此可能跨来源成立——正是我们要避免的那类错误。

    **不变量**

    1. **地址族严格匹配**：$\mathrm{prefix}$ 的 IP 版本（4 或 6）必须与 $\alpha$ 严格一致。
    2. **身份与状态解耦**：本身份模型只包含确定"断言哪条路由"所必须的键，
       不包含路由下一跳、AS_PATH、Local Preference 等可变状态属性。
    3. **视图进身份**：不同视图是不同可观测量，`domain` 因此天然不同。

    **`loc_rib` 的 `domain` 格式保持历史形状**

    六个段 `["BGP_ROUTE", device, vrf, afi_safi, table, prefix]` 与扩展前逐字节相同，
    已入库的 Loc-RIB 证据继续匹配。只有带 Peer 的视图才追加一段，不会让历史证据失效。
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    table: RouteView
    peer: Annotated[IPvAnyAddress, BeforeValidator(_require_ip)] | None = None
    prefix: RoutePrefix

    @classmethod
    def conditional_required_keys(cls, identity: Mapping[str, object]) -> frozenset[str]:
        r"""逐 Peer 视图缺 `peer` 时，把它报成"缺身份键"而不是"非法 Claim"。

        这个区别决定上层行为：`IncompleteObjectIdentity` 会让调用方走**对象发现**
        （去查这个 Peer 是谁），而 `ContractViolation` 只会被记成一条被拒的断言。
        对"我知道要看 pre-policy 的这条前缀，但还没确定是哪个邻居"这种真实状态，
        前者才是正确的下一步。

        `table` 缺失或非法时返回空集：那是 `RouteView` 的值域问题，交给
        `Literal` 报错，不要在这里伪装成缺键。
        """
        view = identity.get("table")
        if view is None:
            return frozenset()
        normalized = _normalize_route_view(view)
        if normalized == "loc_rib":
            return frozenset()
        # 只有**已知的**逐 Peer 视图才要求 peer。未知视图名不在 `_ROUTE_VIEWS` 里，
        # 应交给 `Literal` 报值域错误，而不是先被伪装成"缺 peer"。
        if normalized in _ROUTE_VIEWS and identity.get("peer") in (None, ""):
            return frozenset({"peer"})
        return frozenset()

    @model_validator(mode="after")
    def validate_view_selector(self) -> "BgpRouteIdentity":
        r"""校验地址族，以及"视图 ↔ Peer 选择子"的条件必填关系。"""
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        if self.table == "loc_rib":
            if self.peer is not None:
                raise ValueError(
                    "loc_rib is the best-path selection result, not a per-peer view; "
                    "assert per-peer presence with adj_rib_in_post_policy or adj_rib_out"
                )
        elif self.peer is None:
            raise ValueError(
                f"{self.table} is a per-peer view; 'peer' is required to identify the route"
            )
        return self

    @property
    def domain(self) -> str:
        r"""生成与 L2 BGP 路由覆盖域对齐的规范化 JSON 域标识。

        `loc_rib`（无 Peer 选择子）：

        ```text
        ["BGP_ROUTE", device, vrf, afi_safi, table, prefix]
        ```

        逐 Peer 视图：

        ```text
        ["BGP_ROUTE", device, vrf, afi_safi, table, peer, prefix]
        ```

        两种长度并存是刻意的：前者与扩展前的格式完全一致，后者把 Peer 纳入域，
        因此"从 A 收到的路由"与"从 B 收到的路由"永远不可能落在同一个覆盖域里。
        """
        parts = ["BGP_ROUTE", self.device, self.vrf, self.afi_safi, self.table]
        if self.peer is not None:
            parts.append(str(self.peer))
        parts.append(str(self.prefix))
        return json.dumps(parts, separators=(",", ":"))

    def proof_domain(self, semantics: PrefixQuerySemantics) -> str:
        r"""生成带前缀查询语义的**证明域**（Coverage Domain）。

        与 `domain`（对象身份域，6/7 段）不同，证明域把查询语义作为
        判别维度追加到末尾：

        ```text
        ["BGP_ROUTE", device, vrf, afi_safi, table, prefix, semantics]
        ```

        （带 Peer 的逐 Peer 视图在 `prefix` 前含 `peer` 段。）

        同一前缀在不同语义下的证据落在不同证明域：`EXACT_PREFIX` 的“空结果”
        与 `COVERING_PREFIXES` 的“空结果”含义不同，永远不能互相顶替。
        需求层、Support 判定与能力层都必须用同一个证明域对齐。

        Args:
            semantics: 本次验证采用的查询语义。

        Returns:
            规范化后的证明域字符串。
        """
        parts = ["BGP_ROUTE", self.device, self.vrf, self.afi_safi, self.table]
        if self.peer is not None:
            parts.append(str(self.peer))
        parts.append(str(self.prefix))
        parts.append(semantics.value)
        return json.dumps(parts, separators=(",", ":"))


class IpRouteIdentity(ObjectIdentity):
    r"""某条 IP 路由表条目的确定性身份（zebra IP RIB / Linux FIB）。

    ```text
    ["IP_ROUTE", device, vrf, afi_safi, table, prefix]
    ```

    与 `BgpRouteIdentity` 的三个关键区别：

    1. **没有 `peer`**：IP RIB/FIB 是最优路径选择与转发平面安装的结果，不隶属于
       某个 BGP 邻居。前缀是否在 RIB/FIB 里与"它从谁收到"无关；
    2. **表选择子只有 `ip_rib` 与 `fib`**（`IpRouteTable`）：`ip_rib` 是 zebra 的
       IP 路由表（多协议汇聚后的最优路由），`fib` 是 Linux 主路由表（实际转发平面）。
       两者都是**本机最终结果**，不是逐邻居视图；
    3. **身份键保持在六个段**：设备、VRF、地址族、表、前缀按序编码，与
       BGP 的 7/8 段域不共用长度，避免两套路由身份互相串味。

    **为什么不设"covering"这类相对位置**

    可达性断言（如"主机 10.0.0.1 是否可达"）是**查询语义**问题（`COVERING_PREFIXES`），
    不是**身份**维度：身份只确定"断言哪条前缀的路由表状态"。回答
    "FIB 里是否有 10.0.0.1/32" 与 "FIB 里是否有某条覆盖路由" 由请求语义与
    `IpRouteCapability.supported_semantics` 决定，身份本身保持精确前缀。
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    table: IpRouteTable
    prefix: RoutePrefix

    @model_validator(mode="after")
    def validate_family(self) -> "IpRouteIdentity":
        r"""前缀地址族必须与 `afi_safi` 严格一致。"""
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self

    @property
    def domain(self) -> str:
        r"""生成与 L2 IP 路由覆盖域对齐的规范化 JSON 域标识。"""
        return json.dumps(
            ["IP_ROUTE", self.device, self.vrf, self.afi_safi, self.table, str(self.prefix)],
            separators=(",", ":"),
        )

    def proof_domain(self, semantics: PrefixQuerySemantics) -> str:
        r"""生成带查询语义的证明域（Coverage Domain）。

        查询语义决定"空结果意味着什么"：`EXACT_PREFIX` 的"FIB 里没有这条前缀"
        与 `FULL_TABLE` 的"表里没有这条前缀"是有区别的，因此语义进入证明域，
        不同语义的空结果永远不能互相顶替。
        """
        return json.dumps(
            [
                "IP_ROUTE",
                self.device,
                self.vrf,
                self.afi_safi,
                self.table,
                str(self.prefix),
                semantics.value,
            ],
            separators=(",", ":"),
        )


def default_route_query_semantics(prefix: RoutePrefix) -> PrefixQuerySemantics:
    r"""按前缀性质确定 `EXISTS(BGP_ROUTE, ...)` 的概率语义（确定性规则）。

    - **宿主前缀**（IPv4 `/32`、IPv6 `/128`）：断言的是“目标（主机/地址）是否
      被 Loc-RIB 覆盖/可达”，不是“存在一条 `/32` 的精确路由”。因此采用
      `COVERING_PREFIXES` 语义：只要存在任意覆盖该地址的前缀（含 `/32` 本身）
      即成立。这**既不是**把主机推断成某个具体 `/24`（不做任意前缀推断），
      **也不是**把主机查询降级成一次只能证明 `/32` 缺席的精确查询。
    - **真实网络前缀**（如 `/24`、`/30`）：断言的是“该网络自身作为一条路由
      存在”，采用 `EXACT_PREFIX` 语义。

    该规则对前缀本身确定性判定（`prefixlen == max_prefixlen` 即宿主前缀），
    不依赖 LLM、不读取 Ground Truth，前景规划层与 Checker 据此推导出**相同**
    的证明域。

    Args:
        prefix: 已规范化的路由网络前缀。

    Returns:
        该前缀在 `EXISTS(BGP_ROUTE)` 下应采用的查询语义。
    """
    if prefix.prefixlen == prefix.max_prefixlen:
        return PrefixQuerySemantics.COVERING_PREFIXES
    return PrefixQuerySemantics.EXACT_PREFIX


class BgpPeerIdentity(ObjectIdentity):
    r"""BGP 对等体（Neighbor 会话）的确定性唯一身份。

    **形式化定义**

    设 BGP Peer 身份为四元组：

    \[
    \iota_{\mathrm{peer}} = (d, v, \alpha, \mathrm{peer})
    \in \Sigma^{+} \times \Sigma^{+} \times \{\mathrm{ipv4}, \mathrm{ipv6}\}
    \times \mathcal A_{\mathrm{ip}}
    \]

    其中：
    - $d$ 为宿主设备名称（`device`）；
    - $v$ 为所属 VRF（`vrf`）；
    - $\alpha$ 为该邻居会话协商/使能的路由地址族（`afi_safi`）；
    - $\mathrm{peer}$ 为对等体 IP 地址（`peer`）。

    **关键语义（RFC 8950 / Transport 解耦）**
    BGP 对等体的底层传输层 IP 地址（`peer`）与会话承载的路由地址族（`afi_safi`）是正交的。
    例如可以通过 IPv4 对等体传输 IPv6 路由（IPv6 over IPv4 BGP），因此不强制要求
    `peer` 的 IP 版本与 `afi_safi` 相同。

    **`domain` 是五段，与邻居清单的四段域不同**

    ```text
    ["BGP_PEER", device, vrf, afi_safi, peer]
    ```

    邻居枚举的证据域是 `["BGP_PEER", device, vrf, afi_safi]`：它描述“这张清单”。
    本身份多出最后一段，因为“这个会话”才是可断言的主体。两个域**不相等**，
    于是：

    - 一次枚举观测不会被当成单 Peer 证据（反之亦然）；
    - “清单里出现过邻居 A”无法满足“A 当前是 Established”的证据需求。

    这不是命名洁癖，而是 Step 1 里“单对象属性型谓词”的前提：如果两者共用一个域，
    精确查询就白做了。

    **`afi_safi` 是断言上下文，不证明地址族可用**

    `ESTABLISHED` 描述的是 BGP 会话状态机，不是“该 AFI/SAFI 已协商、正在交换路由”。
    需要证明后者时应另立属性或 Claim，不能从本对象的取值外推。
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    # The neighbor transport can use a different address family.
    peer: Annotated[IPvAnyAddress, BeforeValidator(_require_ip)]

    @property
    def domain(self) -> str:
        r"""单 Peer 会话的证据域标识（与 `BgpPeerSessionScope.domain` 逐字节一致）。

        与能力层共用同一段顺序与紧凑编码，使 `EvidenceRecord.subject_key`、
        `Coverage.domain` 与 Claim 身份可以精确对齐；任何一处改动都必须同步另一处
        （有测试守护两边的相等关系）。
        """
        parts = ["BGP_PEER", self.device, self.vrf, self.afi_safi, str(self.peer)]
        return json.dumps(parts, separators=(",", ":"))


class RoutingPolicyIdentity(ObjectIdentity):
    """A whole routing policy in one explicit evaluation scope.

    A policy identity is NOT the identity of any one route-map entry.
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    stage: IdentityName
    policy_name: IdentityName

    @property
    def domain(self) -> str:
        return json.dumps(
            ["ROUTING_POLICY", self.device, self.vrf, self.afi_safi, self.stage, self.policy_name],
            separators=(",", ":"),
        )


class RouteMapEntryIdentity(ObjectIdentity):
    r"""路由策略节点（Route-Map / Policy-Statement 条目）的确定性唯一身份。

    由宿主设备、策略名称与条目序号（Sequence Number）唯一确定：

    \[
    \iota_{\mathrm{rule}} = (d, \mathrm{policy\_name}, \mathrm{sequence})
    \in \Sigma^{+} \times \Sigma^{+} \times \mathbb N^{+}
    \]

    序号必须为严格大于 0 的正整数（`gt=0`）。
    """

    policy_name: IdentityName
    sequence: IdentityNumber = Field(gt=0)


VRRP_PRIORITY_MIN = 0
VRRP_PRIORITY_MAX = 255


class VrrpInstanceIdentity(ObjectIdentity):
    r"""VRRP 虚拟路由器冗余协议实例的确定性唯一身份。

    由宿主设备、绑定接口、VRID 虚拟路由器 ID 与 IP 地址族确定：

    \[
    \iota_{\mathrm{vrrp}} = (d, \mathrm{interface}, \mathrm{vrid}, \mathrm{family})
    \in \Sigma^{+} \times \Sigma^{+} \times [1, 255] \times \{\mathrm{ipv4}, \mathrm{ipv6}\}
    \]

    VRID 必须落在标准协议合法取值区间 $[1, 255]$。
    """

    interface: IdentityName
    vrid: IdentityNumber = Field(ge=1, le=255)
    family: IPFamily

    @property
    def domain(self) -> str:
        """The device-wide VRRP read reports individually identified instances."""
        return json.dumps(["VRRP_STATUS", self.device], separators=(",", ":"))


class VlanIdentity(ObjectIdentity):
    r"""某台设备上的一个二层 VLAN 广播域标识。

    \[
    \iota_{\mathrm{vlan}}=(d, \mathrm{vlan\_id}) \in \Sigma^{+} \times [1, 4094]
    \]

    其中 $d$ 是宿主设备、$\mathrm{vlan\_id}$ 是三十二位 VLAN 标识
    （IEEE 802.1Q 合法区间 $[1, 4094]$）。

    **VLAN 不是接口，也不表示转发状态**

    本身份只标识“设备的 VLAN X”这个广播域对象，不说明该 VLAN 被绑在哪个接口、
    接口是否活着、标签上有没有流量。绑定关系由网络视图关系
    `VLAN_CONFIGURED_ON_INTERFACE` 表达，其 `caveat` 明确“不证明接口 up /
    link 承载该标签 / 有流量”。
    """

    vlan_id: IdentityNumber = Field(ge=1, le=4094)


class BgpSessionState(StrEnum):
    r"""BGP 对等体会话状态枚举（RFC 4271 BGP Finite State Machine）。

    定义 BGP 邻居连接生命周期中的规范化会话状态：
    - `Idle`：初始状态，拒绝所有入向连接；
    - `Connect`：等待 TCP 连接建立；
    - `Active`：TCP 连接未能建立，尝试重试；
    - `OpenSent`：TCP 连接已建立，已发送 OPEN 报文；
    - `OpenConfirm`：已收到对端 OPEN 报文并发送 KEEPALIVE；
    - `Established`：BGP 会话正式建立，可正常交换 UPDATE 报文。

    **这是断言属性域，不是观测域**：设备还可能报告 `Deleted` 这类非 FSM 的短暂
    标记，它属于观测（`anthill.contracts.enums.BgpPeerState`），不进本枚举。
    把观测状态直接当属性取值，会让“邻居正在消失”变成一个合法断言值。
    """

    IDLE = "Idle"
    CONNECT = "Connect"
    ACTIVE = "Active"
    OPEN_SENT = "OpenSent"
    OPEN_CONFIRM = "OpenConfirm"
    ESTABLISHED = "Established"


_ATTRIBUTE_TYPES: Mapping[ObjectType, Mapping[str, type[StrEnum]]] = {
    ObjectType.BGP_PEER: {"session_state": BgpSessionState},
}


_DEFAULT_SCHEMAS: Mapping[ObjectType, type[ObjectIdentity]] = {
    ObjectType.DEVICE: DeviceIdentity,
    ObjectType.INTERFACE: InterfaceIdentity,
    ObjectType.BGP_ROUTE: BgpRouteIdentity,
    ObjectType.IP_ROUTE: IpRouteIdentity,
    ObjectType.BGP_PEER: BgpPeerIdentity,
    ObjectType.ROUTE_MAP_ENTRY: RouteMapEntryIdentity,
    ObjectType.ROUTING_POLICY: RoutingPolicyIdentity,
    ObjectType.VRRP_INSTANCE: VrrpInstanceIdentity,
    ObjectType.VLAN: VlanIdentity,
}
_SCOPE_FIELDS = ("device", "vrf", "afi_safi", "table")

#: 对象身份键 → `InvestigationTarget` 字段名的**显式**映射。
#:
#: 只有这里列出的键会被投影到目标上，键名不会跨对象类型复用：`INTERFACE.name`
#: 在这里改名为 `interface`，而 `ROUTE_MAP_ENTRY` 的 `name`（如果有）不会被
#: 误当成接口名，因为映射是按 `ObjectType` 查表的。
_TARGET_SELECTOR_FIELDS: Mapping[ObjectType, Mapping[str, str]] = {
    ObjectType.DEVICE: {},
    ObjectType.INTERFACE: {"name": "interface"},
    ObjectType.BGP_ROUTE: {
        "vrf": "vrf",
        "afi_safi": "afi_safi",
        "table": "table",
        # 只有逐 Peer 视图才有这个键；`loc_rib` 的身份里没有它，投影时跳过。
        "peer": "peer",
        "prefix": "prefix",
    },
    ObjectType.IP_ROUTE: {
        "vrf": "vrf",
        "afi_safi": "afi_safi",
        "table": "table",
        "prefix": "prefix",
    },
    ObjectType.BGP_PEER: {"vrf": "vrf", "afi_safi": "afi_safi", "peer": "peer"},
    ObjectType.ROUTING_POLICY: {
        "vrf": "vrf",
        "afi_safi": "afi_safi",
        "stage": "stage",
        "policy_name": "policy_name",
    },
    ObjectType.ROUTE_MAP_ENTRY: {"policy_name": "policy_name", "sequence": "sequence"},
    ObjectType.VRRP_INSTANCE: {"interface": "interface", "vrid": "vrid", "family": "family"},
}


def investigation_selectors(
    object_type: ObjectType, identity: ObjectIdentity | Mapping[str, object]
) -> dict[str, object] | None:
    r"""把对象身份投影成 `InvestigationTarget` 的字段映射。

    投影只改字段名、不改语义：`vrid` / `sequence` 的取值交给
    `InvestigationTarget` 按与身份一致的约束（`vrid ∈ [1,255]`、`sequence > 0`）
    校验，不补默认值也不猜。

    Args:
        object_type: 对象所属类型。
        identity: 类型化身份，或已规范化的身份映射（`Claim.subject.identity`）。

    Returns:
        `{"device": ..., <目标字段>: <值>, ...}`；对象类型未登记投影规则时返回
        `None`，由调用方拒绝该目标，而不是猜一套默认映射。
    """
    fields = _TARGET_SELECTOR_FIELDS.get(object_type)
    if fields is None:
        return None
    is_model = isinstance(identity, ObjectIdentity)
    dumped = (
        dict(identity.model_dump(mode="json")) if is_model else dict(identity)
    )
    if not isinstance(dumped.get("device"), str) or not dumped["device"]:
        # 没有宿主设备就构造不出精确目标；不猜设备，交由调用方走对象发现。
        return None
    selectors: dict[str, object] = {"device": dumped["device"]}
    for source, target_field in fields.items():
        if source not in dumped:
            if is_model:
                # 身份模型必然带全部字段：键缺失是开发期契约错误，不是“缺字段”。
                raise ContractViolation(
                    f"{object_type.value}: identity has no selector key {source!r}"
                )
            # 规范化后的身份映射允许省略可选选择子（如 `loc_rib` 的 `peer`）：
            # 缺键与 null 同义，都表示“这个维度没有约束”。
            continue
        value = dumped[source]
        if value is None:
            # 不把 None 写进目标：`InvestigationTarget` 的默认值就是“未约束”，
            # 显式塞 None 只会让目标比较多一条无意义的字段。
            continue
        selectors[target_field] = value
    return selectors


class IncompleteObjectIdentity(ContractViolation):
    r"""对象身份缺失关键必需键异常（触发对象发现流程）。

    **核心设计原则（Section 4.3）**：
    “如果 Agent 尚不知 VRID，它应使用 ObjectSelector 先发现实例，不能随意猜一个主键补齐 Schema。”
    当提议的 `ObjectRef` 缺少必需身份键（如缺少 peer 或 vrid）时抛出此异常，
    其中保留了明确的 `missing_keys`，
    使调用方或上层编排器能明确发起对应的对象发现（Object Discovery）任务。

    Attributes:
        object_type: 发生缺失的对象类型。
        missing_keys: 缺失的必需身份键集合。
    """

    def __init__(self, object_type: ObjectType, missing_keys: frozenset[str]) -> None:
        self.object_type = object_type
        self.missing_keys = missing_keys
        keys = ", ".join(sorted(missing_keys))
        super().__init__(
            f"{object_type.value}: missing object identity keys: {keys}. Discover the object first."
        )


class ObjectSchemaRegistry:
    r"""网络对象身份规范注册表（L3 Object Schema Catalog，$\mathcal S_O$）。

    负责维护受支持网络实体对象的类型化 Schema，并提供权威的类型安全校验与作用域约束检查。

    **不变量与关键原则**

    1. **必需身份键完备性**：
       引用的对象必须包含对应 Schema 声明的所有必填身份键，缺失时抛出 `IncompleteObjectIdentity`；
       禁止 Agent 自行猜测未知的关键键值。

    2. **身份与可变状态严格分离**：
       `ObjectRef.identity` 中若包含 Schema 声明之外的额外键
       （如可变状态属性 `session_state`、`oper_status` 等），
       将被作为非法输入直接拒绝（抛出 `ContractViolation`）。

    3. **Claim Scope 细化与一致性约束（$\sigma_1 \sqsubseteq \sigma_2$）**：
       当断言附带 `ClaimScope` 时，Scope 声明的维度（若非空）必须与对象身份中的对应字段严格一致。
       两者在设备、VRF、地址族或表类型上发生冲突属于非法 Claim。
    """

    def __init__(self) -> None:
        self._schemas = dict(_DEFAULT_SCHEMAS)

    def identity_schema(self, object_type: ObjectType) -> dict[str, object]:
        schema = self._schemas.get(object_type)
        return schema.model_json_schema() if schema is not None else {}

    def register(self, object_type: ObjectType, schema: type[ObjectIdentity]) -> None:
        r"""注册新的对象类型身份 Schema。

        Args:
            object_type: 对象类型枚举标识。
            schema: 继承自 `ObjectIdentity` 的强类型模型类。

        Raises:
            ContractViolation: 当该对象类型已注册时。
        """
        if object_type in self._schemas:
            raise ContractViolation(f"duplicate object schema: {object_type.value}")
        self._schemas[object_type] = schema

    def validate_object(self, ref: ObjectRef, scope: ClaimScope | None = None) -> ObjectIdentity:
        r"""校验未结构化的对象引用 `ObjectRef`，并可选校验断言作用域的一致性。

        Args:
            ref: 待验证的对象引用实例。
            scope: 可选关联的断言作用域 `ClaimScope`。

        Returns:
            类型化、已完成规范化与值域检验的 `ObjectIdentity` 实例。

        Raises:
            IncompleteObjectIdentity: 当缺少必需身份键时。
            ContractViolation: 当存在未定义额外键、字段取值非法、或作用域发生冲突时。
        """
        schema = self._schemas.get(ref.object_type)
        if schema is None:
            raise ContractViolation(f"object type not registered: {ref.object_type.value}")

        required = {name for name, field in schema.model_fields.items() if field.is_required()}
        missing = required - ref.identity.keys()
        # 条件必需键（如逐 Peer 视图的 `peer`）按已给出的键判断；键在但值为空也算缺。
        missing |= {
            name
            for name in schema.conditional_required_keys(ref.identity)
            if ref.identity.get(name) in (None, "")
        }
        if missing:
            raise IncompleteObjectIdentity(ref.object_type, frozenset(missing))
        extra = ref.identity.keys() - schema.model_fields.keys()
        if extra:
            raise ContractViolation(f"unexpected object identity keys: {', '.join(sorted(extra))}")

        try:
            identity = schema.model_validate(ref.identity)
        except ValidationError as exc:
            details = ", ".join(
                f"{'.'.join(map(str, error['loc'])) or 'identity'}: {error['msg']}"
                for error in exc.errors()
            )
            raise ContractViolation(f"{ref.object_type.value}: {details}") from exc
        if scope is not None:
            self._validate_scope(identity, scope)
        return identity

    def validate_claim(self, claim: AtomicClaim) -> ObjectIdentity:
        r"""在谓词校验前，对 AtomicClaim 的主题（subject）与作用域（scope）执行一致性校验。

        Args:
            claim: 待校验的原子断言对象。

        Returns:
            校验通过的类型化对象身份。
        """
        return self.validate_object(claim.subject, claim.scope)

    def validate_attribute_value(self, object_type: ObjectType, attribute: str, value: str) -> str:
        r"""根据 Object Schema 校验目标对象的属性名及其预期取值合法性，并返回规范化字符串。

        **契约设计（Section 4.3 & 练习要求）**
        等值断言谓词（`EQUALS`）不能直接把用户/Agent 提供的任意属性和字符串盲目传给 Checker。
        必须经由本方法验证：
        1. 该对象类型是否确实拥有该属性
           （如 `BGP_PEER` 拥有 `session_state`，而 `BGP_ROUTE` 无此属性）；
        2. 传入的预期值是否属于该属性严格限定的值域（如 `BgpSessionState`）。
        3. 对合法输入执行大小写不敏感归一化（如 `"ESTABLISHED"` 归一化为 `"Established"`）。

        Args:
            object_type: 对象类型枚举。
            attribute: 待检查的属性名。
            value: 待检验的目标属性值字符串。

        Returns:
            归一化后的规范化属性值。

        Raises:
            ContractViolation: 当属性未知或属性值超出合法值域时。
        """
        value_type = _ATTRIBUTE_TYPES.get(object_type, {}).get(attribute)
        if value_type is None:
            raise ContractViolation(f"unknown attribute {attribute!r} for {object_type.value}")

        token = value.casefold()
        for member in value_type:
            if token in (member.name.casefold(), member.value.casefold()):
                return member.value
        raise ContractViolation(f"invalid value for {object_type.value}.{attribute}")

    @staticmethod
    def normalized_scope(identity: ObjectIdentity, scope: ClaimScope) -> ClaimScope:
        """Canonicalize a validated scope using only dimensions proven by the identity."""
        fields = identity.model_dump()
        values = scope.model_dump()
        for name in ("vrf", "afi_safi", "table"):
            if values[name] is None:
                values[name] = fields.get(name)
        if values["afi_safi"] is None and isinstance(identity, VrrpInstanceIdentity):
            values["afi_safi"] = identity.family
        values["afi_safi"] = _normalize_family(values["afi_safi"])
        values["table"] = _normalize_table(values["table"])
        return ClaimScope.model_validate(values)

    @staticmethod
    def _validate_scope(identity: ObjectIdentity, scope: ClaimScope) -> None:
        fields = identity.model_dump()
        for name in _SCOPE_FIELDS:
            supplied = getattr(scope, name)
            if supplied is None:
                continue
            try:
                _require_name(supplied)
            except ValueError as exc:
                raise ContractViolation(f"invalid claim scope {name}: {exc}") from exc

            expected = fields.get(name)
            if name == "afi_safi":
                supplied = _normalize_family(supplied)
                if isinstance(identity, VrrpInstanceIdentity):
                    expected = identity.family
            elif name == "table":
                supplied = _normalize_table(supplied)

            if expected is not None and supplied != expected:
                raise ContractViolation(f"claim scope {name} conflicts with object identity")


_DEFAULT_REGISTRY = ObjectSchemaRegistry()


def validate_object(ref: ObjectRef, scope: ClaimScope | None = None) -> ObjectIdentity:
    r"""使用内置全局注册表校验对象引用及作用域兼容性的快捷函数。

    Args:
        ref: 待验证的对象引用实例。
        scope: 可选关联的断言作用域。

    Returns:
        转换后的强类型 `ObjectIdentity` 实例。
    """
    return _DEFAULT_REGISTRY.validate_object(ref, scope)
