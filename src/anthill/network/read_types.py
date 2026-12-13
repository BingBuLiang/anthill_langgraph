from enum import StrEnum

from pydantic import Field, field_validator

from anthill.contracts.base import StrictModel


class PrefixQuerySemantics(StrEnum):
    """前缀查询范围决定返回结果和缺失判断的边界。"""

    EXACT_PREFIX = "exact_prefix"
    """只观测目标前缀本身是否在表中。"""

    COVERING_PREFIXES = "covering_prefixes"
    """观测所有覆盖目标前缀的路由（目标 ⊆ 路由）。"""

    LONGEST_PREFIX_MATCH = "longest_prefix_match"
    """观测覆盖目标前缀的最长（最具体）前缀。"""

    MORE_SPECIFIC_PREFIXES = "more_specific_prefixes"
    """观测严格更具体于目标前缀的路由（路由 ⊂ 目标）。"""

    FULL_TABLE = "full_table"
    """观测整张 Loc-RIB 表。"""


class ObjectType(StrEnum):
    """网络实体对象的类型。

    定义网络拓扑、配置与运行状态模型中各类对象的类型标识。

    状态所属实体:
        网络实体对象的类型。

    特别不能混同的事:
        不同对象类型的身份唯一键（Identity Key）定义各不相同，
        例如 `BGP_ROUTE` 的身份键包含前缀、掩码、VRF、RD 等，
        与 `VRRP_INSTANCE`（由接口与 VRID 确定）完全不同。

    Attributes:
        DEVICE: 一台具体的网络设备对象（身份键只有 `device`）。
        BGP_ROUTE: BGP 路由条目对象（身份键包含 prefix、length、vrf、rd 等）。
        BGP_PEER: BGP 对等体（邻居）会话对象。
        ROUTE_MAP_ENTRY: 路由策略节点（Route-Map / Routing Policy 规则项）对象。
        VRRP_INSTANCE: VRRP 虚拟路由器冗余协议实例对象（身份键不同于 BGP_ROUTE）。
        INTERFACE: 网络物理或逻辑接口对象（身份键包含 device 与接口名）。
        VLAN: 二层广播域标识对象（身份键 device + vlan_id）。
        IP_ROUTE: IP 路由表条目对象（zebra IP RIB / Linux FIB，身份键
            包含 device、vrf、afi_safi、table 与 prefix；不是 BGP 会话对象）。
    """

    DEVICE = "DEVICE"
    """一台具体的网络设备；身份键只有 `device`，不代表它的任何接口。"""

    BGP_ROUTE = "BGP_ROUTE"
    """BGP 路由条目对象（身份键不同于 VRRP_INSTANCE）。"""

    BGP_PEER = "BGP_PEER"
    """BGP 对等体（邻居）会话对象。"""

    ROUTE_MAP_ENTRY = "ROUTE_MAP_ENTRY"
    """路由策略节点（Route-Map / Routing Policy 规则项）对象。"""

    ROUTING_POLICY = "ROUTING_POLICY"
    """路由策略整体对象；区别于其中的单个 ROUTE_MAP_ENTRY。"""

    PREFIX_LIST = "PREFIX_LIST"
    """设备上具名的前缀列表。"""

    VRRP_INSTANCE = "VRRP_INSTANCE"
    """VRRP 实例对象（身份键由接口和 VRID 确定，不同于 BGP_ROUTE）。"""

    INTERFACE = "INTERFACE"
    """网络物理或逻辑接口对象。"""

    VLAN = "VLAN"
    """二层 VLAN 广播域标识对象；不是接口，不表示任何转发状态。"""

    IP_ROUTE = "IP_ROUTE"
    """IP 路由表条目。"""


class BgpPeerState(StrEnum):
    """观测到的 BGP 会话状态。"""

    IDLE = "Idle"
    """初始状态，拒绝所有入向连接。"""

    CONNECT = "Connect"
    """等待 TCP 连接建立。"""

    ACTIVE = "Active"
    """TCP 连接未能建立，正在重试。"""

    OPEN_SENT = "OpenSent"
    """TCP 已建立，已发送 OPEN 报文。"""

    OPEN_CONFIRM = "OpenConfirm"
    """已收到对端 OPEN 并发送 KEEPALIVE。"""

    ESTABLISHED = "Established"
    """会话已建立，可交换 UPDATE。"""

    DELETED = "Deleted"
    """设备报告该邻居刚被删除（短暂标记，不是 FSM 状态）。"""


class ConfigSection(StrEnum):
    """设备配置读取的切片范围。"""

    ALL = "all"
    """整机集成配置。"""

    BGP = "bgp"
    """BGP daemon 专属配置。"""


class InvestigationTarget(StrictModel):
    r"""一个具体的“打算查看哪里”的精确目标；`None` 表示**未指定**，不是“任意”。

    精确授权使用 `matches_exactly()` 比较设备与各维度。读取时由 Host
    按受支持的操作校验参数，比较实际读取范围及委派范围。

    """

    device: str = Field(min_length=1)
    vrf: str | None = None
    afi_safi: str | None = None
    stage: str | None = None  # e.g. bgp_import, bgp_export
    table: str | None = None  # e.g. adj_rib_in_pre_policy
    peer: str | None = None
    prefix: str | None = None
    path_ref: str | None = None
    policy_name: str | None = Field(default=None, min_length=1)
    # INTERFACE 对象的 identities.name，映射到本字段（唯一改名点）。
    interface: str | None = Field(default=None, min_length=1)
    # VRRP_INSTANCE 的整数身份键；取值约束与身份模型一致。
    vrid: int | None = Field(default=None, ge=1, le=255)
    # VRRP_INSTANCE 的地址族（"ipv4" / "ipv6"），与已注册身份一致。
    family: str | None = None
    # ROUTE_MAP_ENTRY 的整数身份键；取值约束与身份模型一致。
    sequence: int | None = Field(default=None, gt=0)

    @field_validator("family")
    @classmethod
    def _normalize_family(cls, value: str | None) -> str | None:
        """与身份模型使用同一套地址族归一化规则。"""
        if value is None:
            return None
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("ipv4_unicast", "ipv6_unicast"):
            return normalized[:4]
        return normalized

    def matches_exactly(self, target: "InvestigationTarget") -> bool:
        """Match each selector dimension. An unspecified dimension matches only itself."""
        return all(
            getattr(self, field) == getattr(target, field)
            for field in InvestigationTarget.model_fields
        )
