"""Read-only operator export of the committed Case Topology Pool."""

from pathlib import Path
from xml.etree import ElementTree as ET

from anthill.case.diagnosis_graph_export import serialize, write_atomic
from anthill.case.diagnosis_graph_svg import wrap, xml_text
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.errors import ContractViolation
from anthill.contracts.relations import OpenTopologyObject, RouteNextHopRef, TopologyNode
from anthill.network.context import TopologyPool


def _object_label(node: TopologyNode) -> str:
    ref = node.object
    identity = ref.identity
    keys = sorted(identity, key=lambda key: (key != "device", key))
    return " · ".join(f"{key}={identity[key]}" for key in keys)


def _render(pool: TopologyPool) -> str:
    """Use a relation-per-row diagram so large or cyclic pools remain legible."""
    width, row_height = 1200, 75
    svg = ET.Element("svg", {"xmlns": "http://www.w3.org/2000/svg", "role": "img"})
    ET.SubElement(svg, "title").text = "Anthill Topology Pool"
    ET.SubElement(svg, "style").text = (
        "text{font-family:system-ui,sans-serif;fill:#18283d} "
        ".heading{font-size:22px;font-weight:700}.caption{font-size:13px;fill:#455870}"
        ".label{font-size:12px}.kind{font-size:11px;font-weight:700;fill:#344965}"
        ".object{fill:#edf4fd;stroke:#6181a9}.reported{fill:#fff5dd;stroke:#a5772f;"
        "stroke-dasharray:5 3}.link{stroke:#536b89;fill:none;stroke-width:1.5}"
        ".dashed{stroke-dasharray:5 3}"
    )
    ET.SubElement(svg, "rect", {"width": "100%", "height": "100%", "fill": "#ffffff"})
    defs = ET.SubElement(svg, "defs")
    marker = ET.SubElement(defs, "marker", {
        "id": "arrow", "viewBox": "0 0 8 8", "refX": "7", "refY": "4",
        "markerWidth": "7", "markerHeight": "7", "orient": "auto",
    })
    ET.SubElement(marker, "path", {"d": "M0 0 L8 4 L0 8 Z", "fill": "#536b89"})

    def text(parent, x, y, value, css):
        ET.SubElement(parent, "text", {"x": str(x), "y": str(y), "class": css}).text = xml_text(value)

    def card(parent, x, y, kind, label, ref, *, reported=False):
        part = ET.SubElement(parent, "g")
        ET.SubElement(part, "title").text = xml_text(f"{kind} · {label} · {ref}")
        ET.SubElement(part, "rect", {
            "x": str(x), "y": str(y), "width": "410", "height": "65", "rx": "7",
            "class": "reported" if reported else "object",
        })
        text(part, x + 12, y + 15, kind, "kind")
        for i, line in enumerate(wrap(label, width=52, max_lines=3)):
            text(part, x + 12, y + 30 + i * 14, line, "label")

    def node_card(parent, x, y, ref):
        node = pool.nodes[ref]
        kind = (node.object.domain_type if isinstance(node.object, OpenTopologyObject)
                else node.object.object_type.value)
        card(parent, x, y, kind, _object_label(node), ref)

    text(svg, 32, 35, "Anthill Topology Pool", "heading")
    text(svg, 32, 58, f"{pool.case_id} · {len(pool.nodes)} nodes · {len(pool.edges)} relations", "caption")
    text(svg, 32, 80, "Dashed = reported endpoint. Binding is shown separately. "
         "Recorded structure is not a verified traffic path.", "caption")
    y = 99
    connected = set()
    for edge in sorted(pool.edges.values(), key=lambda item: (
        _object_label(pool.nodes[item.source]), item.relation_label, item.id,
    )):
        row = ET.SubElement(svg, "g")
        ET.SubElement(row, "title").text = xml_text(
            edge.id + (f" · resolves {edge.resolves}" if edge.resolves else "")
        )
        connected.update(edge.node_refs)
        node_card(row, 32, y, edge.source)
        reported = not isinstance(edge.target, str)
        if isinstance(edge.target, str):
            node_card(row, 758, y, edge.target)
        elif isinstance(edge.target, RouteNextHopRef):
            ref = edge.target
            label = f"{ref.prefix} via {ref.next_hop or '—'} · {ref.routing_context}"
            if ref.out_interface:
                label += f" · {ref.out_interface}"
            card(row, 758, y, "REPORTED NEXT HOP", label, ref.observer, reported=True)
        else:
            ref = edge.target
            card(row, 758, y, "REPORTED NEIGHBOR",
                 f"{ref.reported_device} · {ref.reported_interface} (via {ref.local_interface})",
                 ref.observer, reported=True)
        line = {"x1": "442", "x2": "757", "y1": str(y + 32), "y2": str(y + 32),
                "class": "link dashed" if reported else "link"}
        if edge.directed:
            line["marker-end"] = "url(#arrow)"
        ET.SubElement(row, "line", line)
        for i, label in enumerate(wrap(edge.relation_label, width=34, max_lines=2)):
            text(row, 454, y + 14 + i * 13, label, "kind")
        y += row_height

    isolated = sorted(pool.nodes.keys() - connected, key=lambda ref: (_object_label(pool.nodes[ref]), ref))
    if isolated:
        text(svg, 32, y + 16, "Objects without a recorded relation", "caption")
        y += 24
        for i, ref in enumerate(isolated):
            node_card(svg, 32 if i % 2 == 0 else 758, y + i // 2 * row_height, ref)
        y += (len(isolated) + 1) // 2 * row_height
    if not pool.nodes:
        text(svg, 32, y + 16, "No topology objects were committed for this Case.", "caption")
        y += 30
    svg.attrib.update(width=str(width), height=str(y + 16), viewBox=f"0 0 {width} {y + 16}")
    return ET.tostring(svg, encoding="unicode") + "\n"


def export_topology(db_path: Path, case_id: str, directory: Path) -> tuple[Path, Path]:
    """Export only the structured pool, not raw evidence, prompts or run archives."""
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        try:
            pool = tx.topology(case_id)
        except KeyError as exc:
            raise ContractViolation("TOPOLOGY_EXPORT_CASE_NOT_FOUND") from exc
    topology_json = serialize(pool.model_dump(mode="json"))
    topology_svg = _render(pool)
    directory.mkdir(parents=True, exist_ok=True)
    json_path, svg_path = (directory / f"topology_pool.{ext}" for ext in ("json", "svg"))
    if db_path.resolve() in {json_path.resolve(), svg_path.resolve()}:
        raise ContractViolation("TOPOLOGY_EXPORT_TARGET_IS_STATE_DB")
    write_atomic(json_path, topology_json)
    write_atomic(svg_path, topology_svg)
    return json_path, svg_path
