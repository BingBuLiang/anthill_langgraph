"""Read-only topology relations and candidate paths from authorized observations."""

from ipaddress import IPv4Address, ip_address, ip_interface
from typing import Annotated, Literal
from urllib.parse import unquote

from pydantic import Field, StrictInt, ValidationError, field_validator
from pydantic.json_schema import SkipJsonSchema

from anthill.contracts.base import ProposalText, StrictModel
from anthill.evidence.capture import is_configuration_source
from anthill.evidence.sources import bounded_lookup
from anthill.host.policy import authorized_stdout
from anthill.tools.feedback import FeedbackError, ToolFeedback
from anthill.topology.pool import Query, TopologyPool, content
from anthill.topology.trace import TraceInput
from anthill.topology.versions import entity_ref, topology_version


class QueryTopologyInput(Query):
    """Normalized relation filters for the physical and logical graph readers."""

    layer: Literal["physical", "l2", "l3", "functional"] = "physical"
    vrf: ProposalText = "default"
    vlan: StrictInt | None = Field(default=None, ge=1, le=4094)


class TopologyQueryArguments(StrictModel):
    purpose: ProposalText = Field(max_length=1600, description="说明本次调查目的。")
    layer: Literal["physical", "l2", "l3", "functional"] = "physical"
    device: ProposalText | SkipJsonSchema[None] = Field(
        None, serialization_alias="node", description="设备 ID，物理层也可用精确节点 ID。"
    )
    ip: ProposalText | SkipJsonSchema[None] = Field(
        None, serialization_alias="address", description="仅 physical，匹配 IPv4 或 IPv6 属性。"
    )
    vlan: Annotated[StrictInt, Field(ge=1, le=4094)] | SkipJsonSchema[None] = Field(
        None, description="仅 l2，必填。"
    )
    vrf: ProposalText | SkipJsonSchema[None] = Field(
        None, description="仅 l3，精确 VPN 实例名，省略时查询 default。"
    )
    dst_ip: ProposalText | SkipJsonSchema[None] = Field(
        None, serialization_alias="address", description="仅 l3，必填目的 IPv4。"
    )
    src_ip: ProposalText | SkipJsonSchema[None] = Field(
        None, description="仅 l3，源 IPv4。提供时推演路径，省略 device 和 relation。"
    )
    relation: ProposalText | SkipJsonSchema[None] = Field(None, description="精确关系名。")
    limit: StrictInt = Field(
        default=50,
        ge=1,
        le=200,
        description="路径默认 8 条、最多 32 条分支，其他查询默认 50、最多 200。",
    )

    @field_validator("device", "ip", "vlan", "vrf", "src_ip", "dst_ip", "relation", mode="before")
    @classmethod
    def omit_unused(cls, value):
        if value is None:
            raise ValueError("未使用的字段请省略，不要传 null。")
        return value

    @field_validator("ip", "src_ip", "dst_ip")
    @classmethod
    def validate_ip(cls, value, info):
        (ip_address if info.field_name == "ip" else IPv4Address)(value)
        return value


class QueryTopologyFeedback(ToolFeedback):
    nodes: list[dict] | None = None
    edges: list[dict] | None = None
    truncated: bool | None = None


class QueryTopologyTool:
    name = "query_topology"
    description = (
        "默认 physical 查物理连接或 IP 属性，l2 查 VLAN，functional 查功能依赖。"
        "l3 提供 dst_ip 查路由，同时提供 src_ip 则推演指定路由域候选路径、未决分支和反向路由缺口。"
        "不模拟 NAT 或策略，target 仅表示地址归属。用 observation_refs 回查原文，注意 truncated。"
        "No match does not establish absence."
    )
    input_model = TopologyQueryArguments
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        args = dict(arguments)
        layer = args.get("layer", "physical")
        issues = []
        original = {}

        def reject(field, message):
            issues.append(FeedbackError(path=original.get(field, field), message=message))

        # Accept historical filters without advertising duplicate fields to agents.
        for old, new in (("node", "device"), ("address", "dst_ip" if layer == "l3" else "ip")):
            if old in args:
                if new in args:
                    reject(old, f"与 {new} 重复，请仅保留 {new}。")
                    del args[old]
                else:
                    args[new] = args.pop(old)
                    original[new] = old

        path_query = layer == "l3" and "src_ip" in args
        if path_query:
            args.setdefault("limit", 8)
        try:
            params = self.input_model.model_validate(args)
        except ValidationError as error:
            params = None
            for issue in error.errors(include_url=False):
                field = str(issue["loc"][0])
                message = {
                    "ip": "请输入合法 IPv4 或 IPv6 地址。",
                    "src_ip": "请输入源 IPv4 地址。",
                    "dst_ip": "请输入目的 IPv4 地址。",
                    "purpose": "请填写 1～1600 字符的非空查询目的。",
                    "limit": "请填写 1～32 的整数。" if path_query else "请填写 1～200 的整数。",
                    "device": "请填写非空设备或节点 ID，或省略此字段。",
                    "relation": "请填写非空关系名，或省略此字段。",
                    "vrf": "请填写非空路由域名称，或省略此字段。",
                    "vlan": "请填写 1～4094 的整数。",
                    "layer": "请选择 physical、l2、l3 或 functional。",
                }.get(field, "不支持此字段，请省略。")
                reject(field, message)

        # Cross-field checks also run when an independent field failed parsing.
        if layer in ("physical", "l2", "l3", "functional"):
            for field, expected in (
                ("vlan", "l2"),
                ("ip", "physical"),
                ("vrf", "l3"),
                ("src_ip", "l3"),
                ("dst_ip", "l3"),
            ):
                if field in args and layer != expected:
                    reject(field, f"仅 {expected} 支持 {field}，请省略。")
                if field not in args and layer == expected and field in ("vlan", "dst_ip"):
                    reject(field, f"{layer} 查询必须提供 {field}。")
        if path_query:
            for field in ("device", "relation"):
                if field in args:
                    reject(field, f"路径查询请省略 {field}，查询路由关系请省略 src_ip。")
            if type(args["limit"]) is int and 32 < args["limit"] <= 200:
                reject("limit", "路径查询最多返回 32 条分支。")
        if issues or params is None:
            return QueryTopologyFeedback(status="FAILED", errors=issues)
        if params.src_ip and params.dst_ip:
            return context.topology.logical(
                TraceInput(
                    vrf=params.vrf or "default",
                    source=params.src_ip,
                    destination=params.dst_ip,
                    purpose=params.purpose,
                    limit=params.limit,
                )
            )
        query = QueryTopologyInput.model_validate(
            params.model_dump(by_alias=True, exclude_none=True)
        )
        if query.layer != "physical":
            return context.topology.logical(query)
        result = context.topology.query(query)
        return (QueryTopologyFeedback(status="SUCCEEDED", nodes=result["nodes"],
                                      edges=result["edges"], truncated=result["truncated"]),
                {"selection_version": result["_selection_version"]})


def select_topology(topology, allowed):
    """Each support is conjunctive. Independent supports survive separately."""
    def visible(row):
        return all(allowed(ref, row.basis) for ref in row.sources)

    nodes, edges = {}, {}
    for key, node in topology.nodes.items():
        if node.retracted:
            continue
        supports = list(filter(visible, node.supports))
        if not supports:
            continue
        properties = {k: records for k, values in node.properties.items()
                      if (records := list(filter(visible, values)))}
        nodes[key] = node.model_copy(update={"supports": supports, "properties": properties})
    for key, edge in topology.edges.items():
        if edge.retracted or edge.source not in nodes or edge.target not in nodes:
            continue
        if supports := list(filter(visible, edge.supports)):
            properties = {k: prop.model_copy(update={"supports": rows})
                          for k, prop in edge.properties.items()
                          if (rows := list(filter(visible, prop.supports)))}
            edges[key] = edge.model_copy(update={"supports": supports, "properties": properties})
    # Distinct edges can look identical after unauthorized properties are hidden.
    return TopologyPool.model_construct(case_id=topology.case_id, nodes=nodes, edges=edges)


def matches(value, address):
    if isinstance(value, dict):
        return any(matches(v, address) for v in value.values())
    if isinstance(value, list):
        return any(matches(v, address) for v in value)
    if isinstance(value, str):
        try:
            return (ip_interface(value).ip if "/" in value else ip_address(value)) == address
        except ValueError:
            pass
    return False


def inspect_topology(graph, query: Query):
    address = ip_address(query.address) if query.address else None
    selected = set()
    edges = []
    for edge in sorted(graph.edges.values(), key=lambda e: int(e.id[1:])):
        if edge.retracted:
            continue
        if query.relation and query.relation != edge.relation:
            continue
        if query.node and query.node not in (edge.source, edge.target):
            continue
        if address and not any(matches(prop.value, address) for prop in edge.properties.values()):
            continue
        edges.append(edge)
        selected.update((edge.source, edge.target))
    if not query.relation:
        selected.update(k for k, n in graph.nodes.items()
                        if not n.retracted and (not query.node or k == query.node) and (not address or any(
                            matches(v.value, address) for values in n.properties.values() for v in values
                        )))
    limit = query.limit
    names = sorted(selected)[:limit]
    rows = [content(graph.nodes[k]) for k in names]
    extra = {k for e in edges[:limit] for k in (e.source, e.target)} - set(names)
    rows.extend({"id": k, "type": graph.nodes[k].type} for k in sorted(extra))
    return {"nodes": sorted(rows, key=lambda r: r["id"]), "edges": [content(e) for e in edges[:limit]],
            "truncated": len(selected) > limit or len(edges) > limit}


def recalled_structure(graph, ref):
    key, _, version = ref.partition("@")
    basis = graph.citation_basis().get(key)
    if not basis or version and version != topology_version(basis):
        return None
    name = unquote(key.split(":", 2)[2])
    if key == entity_ref("node", name):
        return {"nodes": [content(graph.nodes[name])]}
    edge = graph.edges[name]
    return {"edges": [content(edge)], "nodes": [content(graph.nodes[n]) for n in sorted({edge.source, edge.target})]}


def authorized_feature_source(case, source, device):
    return (authorized_stdout(case, source) and is_configuration_source(source)
            and source.device.upper() == device.upper())


def source_lookup(tx, case, allow_text, reserve=None):
    lookup = bounded_lookup(tx, case, allow_text, reserve)

    def allowed(ref, basis):
        return basis == "unresolved" if ref == "task:question" else bool(lookup(ref))

    def visible(graph):
        selection = select_topology(graph, allowed)
        # Observation IDs can describe detector hints only. They cannot establish a
        # node, edge, ordinary property, Evidence grant or raw delivery receipt.
        if allow_text:
            for key, node in selection.nodes.items():
                for value in graph.nodes[key].properties.get("observed_features", ()):
                    if len(value.sources) != 1 or not value.sources[0].startswith("O"):
                        continue
                    source = tx.observation(case.case_id, value.sources[0])
                    if authorized_feature_source(case, source, key):
                        node.properties.setdefault("observed_features", []).append(value)
        return selection

    return lookup, visible
