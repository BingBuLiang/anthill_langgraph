r"""FRR 运行配置的语义切片（Step 2-c / P0-3）。

把一次 ``READ_DEVICE_CONFIG`` 的规范化正文（`ConfigSnapshotResponse.raw_lines`）
按**语义对象**切分为多条携带 `source_span` 的配置片段：

- **BGP 邻居**（`bgp_peer`）：``neighbor <addr> remote-as <asn>``；
- **邻居 ↔ 策略绑定**（`peer_policy_binding`）：地址族内
  ``neighbor <addr> route-map <NAME> in|out``；
- **route-map 条目**（`route_map_sequence`）：``route-map <NAME> <permit|deny> <SEQ>``
  及其缩进的 ``match ip address prefix-list`` 子句；
- **prefix-list**（`prefix_list`）：顶层
  ``ip prefix-list <NAME> [seq <N>] <permit|deny> <prefix>``。

**为什么必须逐对象而非"整份配置一条"**

`PolicySnapshot` 消费的是 route-map 条目 + 前缀表引用组成的**有界策略闭包**，
需要按序列条目与依赖的对象粒度对齐（`ROUTE_MAP_SEQUENCE` → `PREFIX_LIST`）。
一次观测切出的多条事实共享同一个 Observation 与同一个 `source_config_digest`，
但各有精确的 `subject_key` / `coverage.domain` / `source_span`（§4.7 三者映射）。

**不变量与边界**

1. **`source_span` 双行号恒定偏移**：同一片段
   ``raw_line_* - line_* == banner_offset``（由 `ConfigPath` 模型强制），保证人工
   复核能回到原始回显。
2. **不复制配置正文到事实**：`fact` 只放**结构化语义**（动作、序号、前缀、引用名），
   原始正文只通过 `source_span` 定位；`source_config_digest` 由调用方从 Snapshot 附加。
3. **局部残缺不冒充完整闭包**：`normalization_complete` 恒等于 Snapshot 的
   ``completeness == COMPLETE``。正文缺失 `end`（PARTIAL）时，即使某个 route-map
   块自身闭合完整，也不可作为 POLICY_EVALUATES_TO 的完整闭包依据。
4. **不认识就显式记录**：无法解析的 `match` / `set` 子句写入
   `unsupported_features`，由 Checker 决定是否可将闭包用于裁决（当前一律 UNKNOWN），
   **绝不静默忽略**后给出决定。
5. **未绑定的 route-map 不注入猜测作用域**：只有被至少一条绑定引用的 route-map
   才按其 (vrf, afi_safi, stage) 作用域产出 `ROUTING_POLICY` 主体键；无绑定的
   route-map 仍是普通配置对象，但不虚构"它被用在哪个导入/导出阶段"。
6. **部分解析 OK**：无法识别的行不影响其它对象的切片；不认识的行既不冒充事实，
   也不让整份切片失败。
"""

from __future__ import annotations

import json as _json
import re
from enum import StrEnum
from ipaddress import IPv4Network, ip_network
from typing import Any, Final

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import CoverageCompleteness
from anthill.contracts.evidence import ConfigPath

#: 策略语义归一化器身份（Slicer 兼任可信归一化器）。必须与
#: `config/semantics/frr_bgp_import_prefix_exact_v1.yaml` 的
#: ``normalizer_id`` / ``normalizer_versions`` 一致，Checker 据此核对 provenance。
POLICY_NORMALIZER_ID: Final = "frr.route-map.normalizer"
POLICY_NORMALIZER_VERSION: Final = "v1"

#: route-map 绑定方向 → §4.7 覆盖域里的语义名（import / export）。
_DIRECTION_DOMAIN: Final = {"in": "import", "out": "export"}
#: 地址族头第一段 → afi_safi 标识（``ipv4 unicast`` → ipv4）。
_AFI_LABEL: Final = {"ipv4": "ipv4", "ipv6": "ipv6"}


def json_domain(parts: list[str]) -> str:
    r"""把主体成分紧凑编码为全局唯一主体键（与能力/对象层同一编码）。"""
    return _json.dumps(parts, separators=(",", ":"))


class ConfigSliceKind(StrEnum):
    r"""配置语义切片的类型。"""

    BGP_PEER = "bgp_peer"
    PEER_POLICY_BINDING = "peer_policy_binding"
    ROUTE_MAP_SEQUENCE = "route_map_sequence"
    PREFIX_LIST = "prefix_list"


class ConfigSlice(StrictModel):
    r"""一份配置正文中单个语义对象的结构化切片。

    Attributes:
        slice_type: 切片类型。
        subject_key: 该对象的主体域键（§4.7 Subject Identity）。
        coverage_domain: 该对象被观测覆盖的精确目标域（§4.7 Coverage Domain）。
        fact: 规范化语义事实；不复制配置正文。
        source_span: 该切片在原始回显中的来源定位（双行号）。
        normalization_complete: 整份 Snapshot 是否闭口（``completeness == COMPLETE``）。
        unsupported_features: 该对象内无法解析的配置子句。
        platform_version: Snapshot 声明的平台版本。
    """

    slice_type: ConfigSliceKind
    subject_key: str = Field(min_length=1)
    coverage_domain: str = Field(min_length=1)
    fact: dict[str, Any] = Field(default_factory=dict)
    source_span: ConfigPath
    normalization_complete: bool
    unsupported_features: tuple[str, ...] = ()
    platform_version: str | None = None


# ---------------------------------------------------------------------------
# 识别句子：顶层 / 块头 / 缩进子句。
# ---------------------------------------------------------------------------

_PREFIX_LIST_RE: Final = re.compile(
    r"^ip prefix-list\s+(\S+)\s+(?:seq\s+(\d+)\s+)?(permit|deny)\s+(\S+)\s*$"
)
_BGP_BLOCK_RE: Final = re.compile(r"^router\s+bgp\s+(\d+)\s*$")
_ADDRESS_FAMILY_RE: Final = re.compile(r"^address-family\s+(\S+)\s+(\S+)\s*$")
_INTERFACE_RE: Final = re.compile(r"^interface\s+\S+\s*$")
_ROUTE_MAP_HEAD_RE: Final = re.compile(
    r"^route-map\s+(\S+)\s+(permit|deny)\s+(\d+)\s*$"
)
_NEIGHBOR_REMOTE_AS_RE: Final = re.compile(
    r"^neighbor\s+(\S+)\s+remote-as\s+(\d+)\s*$"
)
_NEIGHBOR_ROUTE_MAP_RE: Final = re.compile(
    r"^neighbor\s+(\S+)\s+route-map\s+(\S+)\s+(in|out)\s*$"
)
_MATCH_PREFIX_LIST_REF_RE: Final = re.compile(
    r"^match\s+ip\s+address\s+prefix-list\s+(\S+)\s*$"
)
_MATCH_IPV6_PREFIX_LIST_REF_RE: Final = re.compile(
    r"^match\s+ipv6\s+address\s+prefix-list\s+(\S+)\s*$"
)
_ANY_INDENTED_RE: Final = re.compile(r"^[ \t].*$")

#: 顶层块头（成为 `ConfigPath.blocks` 的一员）：router bgp / route-map / interface。
_TOP_LEVEL_BLOCK_HEAD_RE: Final = re.compile(
    r"^(router\s+bgp\s+\d+|route-map\s+\S+\s+(?:permit|deny)\s+\d+|interface\s+\S+)\s*$"
)


class _RouteMapBlock:
    """一个 route-map 序列条目（块头行 + 缩进子句）。"""

    __slots__ = ("name", "action", "sequence", "header_line", "unsupported", "explicit_match")

    def __init__(self, *, name: str, action: str, sequence: int, header_line: int) -> None:
        self.name = name
        self.action = action
        self.sequence = sequence
        self.header_line = header_line
        self.unsupported: list[str] = []
        self.explicit_match: str | None = None


class _Binding:
    """bgp 块内的一条 neighbor 绑定（remote-as 或 route-map）。"""

    __slots__ = ("peer", "remote_as", "policy", "direction", "afi_safi", "line_no", "block_stack")

    def __init__(
        self,
        *,
        peer: str,
        remote_as: int | None,
        policy: str | None,
        direction: str | None,
        afi_safi: str,
        line_no: int,
        block_stack: list[str],
    ) -> None:
        self.peer = peer
        self.remote_as = remote_as
        self.policy = policy
        self.direction = direction
        self.afi_safi = afi_safi
        self.line_no = line_no
        # 复制栈快照，避免被后续进出块改动影响。
        self.block_stack = list(block_stack)


class _Slicer:
    __slots__ = ("device", "section", "view", "banner_offset", "complete", "platform_version")

    def __init__(
        self,
        *,
        device: str,
        section: str,
        view: str,
        banner_offset: int,
        complete: bool,
        platform_version: str | None,
    ) -> None:
        self.device = device
        self.section = section
        self.view = view
        self.banner_offset = banner_offset
        self.complete = complete
        self.platform_version = platform_version

    def raw(self, line_no: int) -> int:
        return line_no + self.banner_offset

    def span(self, blocks: list[str], line_start: int, line_end: int) -> ConfigPath:
        return ConfigPath(
            blocks=tuple(blocks),
            section=self.section,
            view=self.view,
            line_start=line_start,
            line_end=line_end,
            raw_line_start=self.raw(line_start),
            raw_line_end=self.raw(line_end),
        )


def slice_running_config(
    snapshot: Any,
    *,
    device: str,
    section: str = "bgp",
    view: str = "bgpd",
) -> tuple[ConfigSlice, ...]:
    r"""把一份规范化配置正文切成多个语义对象切片。

    Args:
        snapshot: 已校验的 `ConfigSnapshotResponse`（或其等价形状），必须提供
            `raw_lines`、`banner_offset`、`completeness`、`platform_version`。
        device: 配置所属设备标识。
        section: 请求的配置切片（bgp / all），写入 `ConfigPath` 来源元数据。
        view: 实测视图（bgpd / integrated-vtysh），写入 `ConfigPath` 来源元数据。

    Returns:
        有序的 `ConfigSlice` 元组；没有可识别的语义对象时为空元组。
    """
    raw_lines = _coerce_lines(snapshot)
    banner_offset = int(_attr(snapshot, "banner_offset"))
    complete = _attr(snapshot, "completeness") == CoverageCompleteness.COMPLETE
    platform_version = _attr(snapshot, "platform_version")

    slicer = _Slicer(
        device=device,
        section=section,
        view=view,
        banner_offset=banner_offset,
        complete=complete,
        platform_version=platform_version,
    )

    # 扫描状态
    block_stack: list[str] = []
    bgp_asn: int | None = None
    bgp_af: str = "ipv4"
    route_map_blocks: list[_RouteMapBlock] = []
    current_rm: _RouteMapBlock | None = None
    prefix_lists: dict[str, list[dict[str, Any]]] = {}
    peer_bindings: list[_Binding] = []
    policy_bindings: list[_Binding] = []

    for line_no, raw_line in enumerate(raw_lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped == "!":
            continue
        if stripped == "end":
            break
        if stripped == "exit":
            # 退出当前顶层块：route-map 序列或 router bgp。
            if current_rm is not None:
                current_rm = None
            elif bgp_asn is not None:
                bgp_asn = None
            if block_stack:
                block_stack.pop()
            continue
        if stripped == "exit-address-family":
            bgp_af = "ipv4"
            if block_stack and block_stack[-1].startswith("address-family"):
                block_stack.pop()
            continue

        indented = bool(_ANY_INDENTED_RE.match(raw_line))

        if not indented:
            # ---------------- 顶层句子 ----------------
            m_af = _ADDRESS_FAMILY_RE.match(stripped)
            if m_af is not None and bgp_asn is not None:
                if m_af.group(1) in _AFI_LABEL:
                    bgp_af = _AFI_LABEL[m_af.group(1)]
                block_stack.append(stripped)
                continue
            m_bgp = _BGP_BLOCK_RE.match(stripped)
            if m_bgp is not None:
                bgp_asn = int(m_bgp.group(1))
                bgp_af = "ipv4"
                block_stack.append(stripped)
                continue
            m_rm = _ROUTE_MAP_HEAD_RE.match(stripped)
            if m_rm is not None:
                block = _RouteMapBlock(
                    name=m_rm.group(1),
                    action=m_rm.group(2).upper(),
                    sequence=int(m_rm.group(3)),
                    header_line=line_no,
                )
                route_map_blocks.append(block)
                current_rm = block
                block_stack.append(stripped)
                continue
            if _INTERFACE_RE.match(stripped):
                # 接口块不是本闭包的语义对象；进出一个"忽略"栈元素。
                block_stack.append(stripped)
                continue
            if _PREFIX_LIST_RE.match(stripped):
                entry = _parse_prefix_list_entry(stripped)
                if entry is None:
                    continue
                prefix_lists.setdefault(entry["name"], []).append(
                    {"entry": entry, "line_no": line_no}
                )
                continue
            # 其它顶层单行（hostname / frr version / service / no ... / ipv6 prefix-list）：忽略。
            continue

        # ---------------- 缩进行：属于当前块 ----------------
        if current_rm is not None:
            _consume_route_map_line(current_rm, stripped)
            continue
        if _MATCH_PREFIX_LIST_REF_RE.match(stripped):
            # 理论上不会走到这里（有 current_rm 的 route-map 缩进行已被消费）。
            continue
        if bgp_asn is not None:
            m_neigh = _NEIGHBOR_REMOTE_AS_RE.match(stripped)
            if m_neigh is not None:
                peer_bindings.append(
                    _Binding(
                        peer=m_neigh.group(1),
                        remote_as=int(m_neigh.group(2)),
                        policy=None,
                        direction=None,
                        afi_safi=bgp_af,
                        line_no=line_no,
                        block_stack=block_stack,
                    )
                )
                continue
            m_pol = _NEIGHBOR_ROUTE_MAP_RE.match(stripped)
            if m_pol is not None:
                policy_bindings.append(
                    _Binding(
                        peer=m_pol.group(1),
                        remote_as=None,
                        policy=m_pol.group(2),
                        direction=m_pol.group(3),
                        afi_safi=bgp_af,
                        line_no=line_no,
                        block_stack=block_stack,
                    )
                )
                continue
            m_af = _ADDRESS_FAMILY_RE.match(stripped)
            if m_af is not None and m_af.group(1) in _AFI_LABEL:
                bgp_af = _AFI_LABEL[m_af.group(1)]
                block_stack.append(stripped)
                continue
        # bgp router-id / no bgp ... / network ... 等：忽略，不影响其它切片。

    slices: list[ConfigSlice] = []
    slices.extend(
        _peer_slices(slicer, peer_bindings)
        + _binding_slices(slicer, policy_bindings)
        + _route_map_slices(slicer, route_map_blocks, policy_bindings)
        + _prefix_list_slices(slicer, prefix_lists)
    )
    return tuple(slices)


def _peer_slices(slicer: _Slicer, bindings: list[_Binding]) -> list[ConfigSlice]:
    out: list[ConfigSlice] = []
    for binding in sorted(bindings, key=lambda b: b.line_no):
        afi_safi = binding.afi_safi
        fact: dict[str, Any] = {
            "kind": "bgp_peer",
            "device": slicer.device,
            "peer": binding.peer,
            "remote_as": binding.remote_as,
            "vrf": "default",
            "afi_safi": afi_safi,
            "normalization_complete": slicer.complete,
            "unsupported_features": [],
            "platform_version": slicer.platform_version,
        }
        out.append(
            ConfigSlice(
                slice_type=ConfigSliceKind.BGP_PEER,
                subject_key=json_domain(
                    ["BGP_PEER", slicer.device, "default", afi_safi, binding.peer]
                ),
                coverage_domain=(
                    f"{slicer.device}/default/{afi_safi}/{binding.peer}/bgp-peer-config"
                ),
                fact=fact,
                source_span=slicer.span(
                    binding.block_stack or ["router bgp"], binding.line_no, binding.line_no
                ),
                normalization_complete=slicer.complete,
                platform_version=slicer.platform_version,
            )
        )
    return out


def _binding_slices(slicer: _Slicer, bindings: list[_Binding]) -> list[ConfigSlice]:
    out: list[ConfigSlice] = []
    for binding in sorted(bindings, key=lambda b: b.line_no):
        afi_safi = binding.afi_safi
        direction = binding.direction or "in"
        domain_direction = _DIRECTION_DOMAIN.get(direction, direction)
        fact: dict[str, Any] = {
            "kind": "peer_policy_binding",
            "device": slicer.device,
            "peer": binding.peer,
            "policy": binding.policy,
            "direction": direction,
            "vrf": "default",
            "afi_safi": afi_safi,
            "normalization_complete": slicer.complete,
            "unsupported_features": [],
            "platform_version": slicer.platform_version,
        }
        out.append(
            ConfigSlice(
                slice_type=ConfigSliceKind.PEER_POLICY_BINDING,
                # 关系证据的主体键与对端域对齐，避免 `find()` 精确匹配失败（§4.7）。
                subject_key=json_domain(
                    ["BGP_PEER", slicer.device, "default", afi_safi, binding.peer]
                ),
                coverage_domain=(
                    f"{slicer.device}/default/{afi_safi}/{binding.peer}/"
                    f"{domain_direction}/route-map-binding"
                ),
                fact=fact,
                source_span=slicer.span(
                    binding.block_stack or ["router bgp"],
                    binding.line_no,
                    binding.line_no,
                ),
                normalization_complete=slicer.complete,
                platform_version=slicer.platform_version,
            )
        )
    return out


def _route_map_slices(
    slicer: _Slicer,
    blocks: list[_RouteMapBlock],
    policy_bindings: list[_Binding],
) -> list[ConfigSlice]:
    # route-map 名 → [(afi_safi, stage, direction)]
    scope_by_policy: dict[str, list[tuple[str, str, str]]] = {}
    for binding in policy_bindings:
        if binding.policy is None:
            continue
        stage = "bgp_import" if binding.direction == "in" else "bgp_export"
        scopes = scope_by_policy.setdefault(binding.policy, [])
        if (binding.afi_safi, stage, binding.direction or "in") not in scopes:
            scopes.append((binding.afi_safi, stage, binding.direction or "in"))

    out: list[ConfigSlice] = []
    for block in blocks:
        scopes = scope_by_policy.get(block.name, [])
        for afi_safi, stage, _direction in scopes:
            subject_key = json_domain(
                ["ROUTING_POLICY", slicer.device, "default", afi_safi, stage, block.name]
            )
            match = (
                {"kind": "PREFIX_LIST_REF", "name": block.explicit_match}
                if block.explicit_match is not None
                else None
            )
            fact: dict[str, Any] = {
                "kind": "route_map_sequence",
                "device": slicer.device,
                "route_map": block.name,
                "sequence": block.sequence,
                "action": block.action,
                "match": match,
                "vrf": "default",
                "afi_safi": afi_safi,
                "stage": stage,
                "normalization_complete": slicer.complete,
                "unsupported_features": list(block.unsupported),
                "platform_version": slicer.platform_version,
            }
            out.append(
                ConfigSlice(
                    slice_type=ConfigSliceKind.ROUTE_MAP_SEQUENCE,
                    subject_key=subject_key,
                    coverage_domain=(
                        f"{slicer.device}/default/{afi_safi}/{stage}/"
                        f"route-map:{block.name}/sequence:{block.sequence}"
                    ),
                    fact=fact,
                    source_span=slicer.span(
                        [f"route-map {block.name} {block.action} {block.sequence}"],
                        block.header_line,
                        block.header_line,
                    ),
                    normalization_complete=slicer.complete,
                    unsupported_features=tuple(block.unsupported),
                    platform_version=slicer.platform_version,
                )
            )
    return out


def _prefix_list_slices(
    slicer: _Slicer, groups: dict[str, list[dict[str, Any]]]
) -> list[ConfigSlice]:
    out: list[ConfigSlice] = []
    for name in sorted(groups):
        items = sorted(groups[name], key=lambda item: item["entry"]["sequence"])
        entries = [
            {
                "sequence": item["entry"]["sequence"],
                "action": item["entry"]["action"],
                "prefix": item["entry"]["prefix"],
            }
            for item in items
        ]
        first_line = items[0]["line_no"]
        last_line = items[-1]["line_no"]
        fact: dict[str, Any] = {
            "kind": "prefix_list",
            "device": slicer.device,
            "name": name,
            "afi_safi": "ipv4",
            "entries": entries,
            "normalization_complete": slicer.complete,
            "unsupported_features": [],
            "platform_version": slicer.platform_version,
        }
        out.append(
            ConfigSlice(
                slice_type=ConfigSliceKind.PREFIX_LIST,
                subject_key=json_domain(["PREFIX_LIST", slicer.device, name]),
                coverage_domain=f"{slicer.device}/default/prefix-list:{name}",
                fact=fact,
                source_span=slicer.span([], first_line, last_line),
                normalization_complete=slicer.complete,
                platform_version=slicer.platform_version,
            )
        )
    return out


def _consume_route_map_line(block: _RouteMapBlock, line: str) -> None:
    if _MATCH_PREFIX_LIST_REF_RE.match(line):
        name = _MATCH_PREFIX_LIST_REF_RE.match(line).group(1)
        if block.explicit_match is None:
            block.explicit_match = name
        else:
            block.unsupported.append(
                f"multiple match clauses in route-map {block.name} seq {block.sequence}"
            )
        return
    if _MATCH_IPV6_PREFIX_LIST_REF_RE.match(line):
        block.unsupported.append(
            f"ipv6 prefix-list match in route-map {block.name} seq {block.sequence}"
        )
        return
    # set / on-match / addpath 等其它子句：显式记录，绝不静默忽略。
    block.unsupported.append(line)


def _parse_prefix_list_entry(header: str) -> dict[str, Any] | None:
    match = _PREFIX_LIST_RE.match(header)
    if match is None:
        return None
    name, seq, action, prefix = match.groups()
    try:
        network = ip_network(prefix, strict=False)
    except ValueError:
        return None
    if not isinstance(network, IPv4Network):
        return None
    return {
        "name": name,
        "sequence": int(seq) if seq else 0,
        "action": action.upper(),
        "prefix": str(network),
    }


def _coerce_lines(snapshot: Any) -> tuple[str, ...]:
    raw = _attr(snapshot, "raw_lines")
    if raw is None:
        raise ValueError("config snapshot has no raw_lines")
    return tuple(str(line) for line in raw)


def _attr(snapshot: Any, name: str) -> Any:
    value = getattr(snapshot, name, None)
    if value is None and isinstance(snapshot, dict):
        value = snapshot.get(name)
    return value
