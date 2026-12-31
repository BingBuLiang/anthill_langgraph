"""Current authorized graph and deterministic one-hop queries."""

from typing import Literal
from ipaddress import ip_address, ip_interface
from urllib.parse import unquote

from pydantic import Field, StrictInt, ValidationError

from anthill.tools.feedback import FeedbackError, ToolFeedback

from anthill.evidence.capture import is_configuration_source
from anthill.evidence.sources import bounded_lookup
from anthill.host.policy import authorized_stdout
from anthill.topology.pool import Query, TopologyPool, content
from anthill.topology.versions import entity_ref, topology_version


class QueryTopologyInput(Query):
    """Agent-facing input for an authorized topology query."""

    layer: Literal["physical", "l2", "l3", "functional"] = "physical"
    vlan: StrictInt | None = Field(default=None, ge=1, le=4094)


class QueryTopologyFeedback(ToolFeedback):
    nodes: list[dict] | None = None
    edges: list[dict] | None = None
    truncated: bool | None = None


class QueryTopologyTool:
    name = "query_topology"
    description = ("按精确节点 ID、关系名或 IP 属性查询当前可见拓扑。"
                   "默认 physical。逻辑候选按设备 ID 过滤，l2 需 vlan，l3 需目的 IPv4 address，"
                   "functional 查功能绑定。observation_refs 中每项可直接用于 read_observation 回查取证。结果可能截断，未命中不代表不存在。")
    input_model = QueryTopologyInput
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        try:
            query = self.input_model.model_validate(arguments)
        except ValidationError as error:
            issues = []
            for issue in error.errors(include_url=False):
                path = ".".join(str(part) for part in issue["loc"])
                if path in {"layer", "vlan"}:
                    message = issue["msg"]
                elif path == "address":
                    message = "address 必须是合法 IP 地址，请提交 IPv4 或 IPv6 地址，或省略该字段。"
                elif path == "purpose":
                    message = "purpose 必须是 1～1600 字符且不能全为空白，请填写查询目的。"
                elif path == "limit":
                    message = "limit 必须是 1～200 的整数，或省略以使用默认值 50。"
                elif path in {"node", "relation"}:
                    message = f"{path} 必须是非空字符串，不使用时请省略，不要传 null。"
                else:
                    message = f"不支持字段 {path}，请仅提供查询所需字段。"
                issues.append(FeedbackError(path=path or None, message=message))
            return QueryTopologyFeedback(status="FAILED", errors=issues)
        issues = []
        if (query.layer == "l2") != (query.vlan is not None):
            issues.append(FeedbackError(path="vlan", message="仅 l2 查询必须指定 vlan 1～4094。"))
        if query.layer == "l3" and (not query.address or ip_address(query.address).version != 4):
            issues.append(FeedbackError(path="address", message="l3 查询需指定目的 IPv4 地址。"))
        if query.address and query.layer in {"functional", "l2"}:
            issues.append(FeedbackError(path="address", message="该层请按设备 node 过滤，省略 address。"))
        if issues:
            return QueryTopologyFeedback(status="FAILED", errors=issues)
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
