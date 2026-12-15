"""Deterministic SVG layout for Anthill's two diagnostic views."""

from collections import defaultdict, deque
from hashlib import sha256
from unicodedata import east_asian_width
from xml.etree import ElementTree as ET

PALETTE = {
    "EVIDENCE": ("#EAF1F8", "#4E79A7", "Evidence"),
    "CLAIM": ("#EAF3EC", "#4C956C", "Claim"),
    "HYPOTHESIS": ("#F0EAF7", "#8064A2", "Hypothesis"),
}

EDGE_STYLES = {
    "recorded": ("#54657B", "", "Recorded relation"),
    "counter": ("#A14253", "7 3", "Counterevidence"),
}
UNCERTAIN = {
    "ABSTAINED",
    "UNKNOWN",
    "PROPOSED",
    "RETAINED",
    "OPEN",
    "BLOCKED",
    "STALE",
    "FAILED",
    "UNESTABLISHED",
    "UNDETERMINED",
    "PROVISIONAL",
    "INCOMPLETE",
    "CONTRADICTED",
    "REFUTED",
    "CANDIDATE",
    "UNCHECKED",
    "WEAKENED",
    "HISTORICAL",
    "INVALIDATED",
    "UNRESOLVED",
}
CARD_WIDTH = 328
CARD_GUTTER = 37


def xml_text(value: str) -> str:
    return "".join(
        char
        for char in value
        if char in "\n\r\t"
        or 0x20 <= ord(char) <= 0xD7FF
        or 0xE000 <= ord(char) <= 0xFFFD
        or 0x10000 <= ord(char) <= 0x10FFFF
    )


def columns(value):
    return sum(2 if east_asian_width(char) in {"W", "F", "A"} else 1 for char in value)


def wrap(value, width=36, max_lines=3):
    lines = []
    for raw in xml_text(value).splitlines():
        line = ""
        for word in raw.split():
            if line and columns(f"{line} {word}") <= width:
                line += f" {word}"
                continue
            if line:
                lines.append(line)
                line = ""
            for char in word:
                if columns(line) + columns(char) > width:
                    lines.append(line)
                    line = ""
                line += char
        if line:
            lines.append(line)
    if len(lines) > max_lines:
        end = lines[max_lines - 1].rstrip()
        while columns(end) + columns("…") > width:
            end = end[:-1]
        return [*lines[: max_lines - 1], end + "…"]
    return lines


def style_for(link):
    return "counter" if link["relation"] == "REFUTES" else "recorded"


def layers(nodes, edges):
    by_id = {item["id"]: item for item in nodes}
    pinned = {"CLAIM": 1, "HYPOTHESIS": 2}
    ranks = {identity: pinned.get(item["role"], 0) for identity, item in by_id.items()}
    incoming = dict.fromkeys(by_id, 0)
    successors = defaultdict(list)
    for link in edges:
        source, target = link["source"], link["target"]
        successors[source].append(target)
        incoming[target] += 1
    pending = deque(identity for identity, count in incoming.items() if count == 0)
    while pending:
        identity = pending.popleft()
        for target in successors[identity]:
            ranks[target] = max(ranks[target], ranks[identity] + 1)
            incoming[target] -= 1
            if not incoming[target]:
                pending.append(target)
    group = defaultdict(list)
    for identity, rank in ranks.items():
        group[rank].append(identity)
    return [
        group[rank][offset : offset + 4]
        for rank in sorted(group)
        for offset in range(0, len(group[rank]), 4)
    ]


def render_svg(view):
    title = "Evidence–Claim–Hypothesis graph"
    subtitle = "Recorded evidence and reasoning"
    by_id = {item["id"]: item for item in view["nodes"]}
    rows = layers(view["nodes"], view["edges"])
    indices = {identity: idx for idx, row in enumerate(rows) for identity in row}
    routes = []
    outgoing, incoming = defaultdict(list), defaultdict(list)
    tracks = defaultdict(int)
    sides = [0, 0]
    for link in view["edges"]:
        source, target = link["source"], link["target"]
        a, b = indices[source], indices[target]
        start, end = tracks[a + 1], tracks[b]
        tracks[a + 1] += 1
        rail = None
        if a + 1 != b:
            tracks[b] += 1
            side = len(routes) % 2
            rail = (side, sides[side])
            sides[side] += 1
        outgoing[source].append(link["id"])
        incoming[target].append(link["id"])
        routes.append((link, start, end, rail))

    content_width = max(720, max(map(len, rows), default=0) * (CARD_WIDTH + CARD_GUTTER) - CARD_GUTTER)
    left = 36 + sides[0] * 7
    width = left + content_width + 36 + sides[1] * 7
    card_x = {}
    bands = []
    cards = {}
    y = 134
    for index, row in enumerate(rows):
        bands.append(y)
        y += 22 + 8 * tracks[index]
        height = 0
        x = left + (content_width - (len(row) * (CARD_WIDTH + CARD_GUTTER) - CARD_GUTTER)) / 2
        for identity in row:
            item = by_id[identity]
            details = item["details"]
            status = " · ".join(
                dict.fromkeys(
                    filter(
                        None,
                        (
                            details.get("result_role"),
                            item["status"],
                            details.get("explanation_status"),
                            details.get("applicability"),
                        ),
                    )
                )
            )
            source = details.get("source_label")
            lines_for_label = (
                5
                if item["role"]
                in {
                    "RCA",
                    "ROOT_CAUSE",
                    "MECHANISM",
                    "SYMPTOM",
                }
                else 3
            )
            body = wrap(str(item["label"]), max_lines=lines_for_label) or ["…"]
            raw = details.get("raw_excerpt")
            raw_lines = wrap(raw, 39, 3) if raw else []
            lines = [(text, "status") for text in wrap(status, 42, 2)]
            if source:
                lines.extend((text, "source") for text in wrap(source, 42, 1))
            lines.extend((text, "body") for text in body)
            lines.extend((text, "raw") for text in raw_lines)
            height = max(height, 44 + 18 * len(lines))
            cards[identity] = (x, y, lines, status)
            x += CARD_WIDTH + CARD_GUTTER
        for identity in row:
            card_x[identity] = (cards[identity][0], y, height)
        y += height + 10
    bands.append(y)
    y += 28 + 8 * tracks[len(rows)]

    scope = view["task_scope"]
    notes = []
    if scope.get("readable_devices") or scope.get("excluded_fault_targets"):
        scope_text = "Read scope · " + (", ".join(scope["readable_devices"]) or "—")
        if scope.get("excluded_fault_targets"):
            scope_text += "  /  Excluded fault targets · " + ", ".join(
                scope["excluded_fault_targets"]
            )
        notes.append(scope_text)
    visible_kinds = {
        "external_basis",
        "unresolved_precondition",
        "missing_reference",
        "verification_limitation",
        "unresolved_condition",
        "stop_reason",
        "missing_requirements",
        "missing_facts",
        "evidence_invalidation",
    }
    limitations = list(
        dict.fromkeys(item["text"] for item in view["limitations"] if item["kind"] in visible_kinds)
    )
    notes.extend(limitations[:4])
    if len(limitations) > 4:
        notes.append(f"{len(limitations) - 4} more limitations in the JSON.")
    note_lines = [wrap(note, min(132, (width - 100) // 8), 3) for note in notes]
    legend = list(dict.fromkeys(style_for(link) for link in view["edges"]))
    if not legend:
        legend = ["recorded"]
    legend_rows = (len(legend) + 1) // 2
    details_height = 34 + 21 * sum(map(len, note_lines)) if note_lines else 0
    height = y + 26 * legend_rows + details_height + 40

    root = ET.Element(
        "svg",
        xmlns="http://www.w3.org/2000/svg",
        width=str(width),
        height=str(height),
        viewBox=f"0 0 {width} {height}",
        role="img",
        attrib={"aria-labelledby": "graph-title graph-description"},
    )
    add(root, "title", title, id="graph-title")
    add(
        root,
        "desc",
        subtitle + "\n" + "\n".join(item["text"] for item in view["limitations"]),
        id="graph-description",
    )
    add(
        root,
        "style",
        """
        text {font-family: Inter, 'PingFang SC', 'Noto Sans CJK SC', Arial, sans-serif;
              fill:#172539}
        .title {font-size:32px;font-weight:700} .subtitle {font-size:16px;fill:#52647C}
        .meta,.status,.source {font-size:12px;fill:#4D5C70}
        .role {font-size:12px;font-weight:700;letter-spacing:.55px}
        .body {font-size:14px} .raw {font:12px ui-monospace,Menlo,monospace;fill:#355270}
        .legend,.notes {font-size:13px;fill:#3C4B60}
    """,
    )
    defs = add(root, "defs")
    for kind, (color, _, _) in EDGE_STYLES.items():
        marker = add(
            defs,
            "marker",
            id=f"arrow-{kind}",
            markerWidth=8,
            markerHeight=8,
            refX=7,
            refY=4,
            orient="auto",
            markerUnits="userSpaceOnUse",
        )
        add(marker, "path", d="M0 0 L8 4 L0 8 Z", fill=color)
    add(root, "rect", width=width, height=height, fill="#F6F8FB")
    add(root, "rect", x=0, y=0, width=width, height=119, fill="#E9EFF7")
    add(root, "text", title, x=36, y=45, class_="title")
    add(root, "text", subtitle, x=36, y=73, class_="subtitle")
    add(root, "text", f"{view['result_status']}  /  {view['run_id']}", x=36, y=98, class_="meta")
    edge_group = add(root, "g", id="relations")
    for link, start, end, rail in routes:
        source, target = link["source"], link["target"]
        x, sy, box_height = card_x[source]
        sx = x + port(outgoing[source], link["id"])
        x, ty, _ = card_x[target]
        tx = x + port(incoming[target], link["id"])
        outgoing_y = bands[indices[source] + 1] + 5 + start * 8
        points = [(sx, sy + box_height), (sx, outgoing_y)]
        if rail is not None:
            side, offset = rail
            rail_x = 26 + offset * 7 if side == 0 else width - 26 - offset * 7
            incoming_y = bands[indices[target]] + 5 + end * 8
            points.extend([(rail_x, outgoing_y), (rail_x, incoming_y), (tx, incoming_y)])
        else:
            points.append((tx, outgoing_y))
        points.append((tx, ty - 1))
        kind = style_for(link)
        color, dash, _ = EDGE_STYLES[kind]
        path = add(
            edge_group,
            "polyline",
            id=link["id"],
            fill="none",
            stroke=color,
            stroke_width=1.4,
            stroke_dasharray=dash,
            marker_end=f"url(#arrow-{kind})",
            data_relation=link["relation"],
            points=" ".join(f"{x},{y}" for x, y in points),
        )
        raw = link["original_edge"] or {}
        add(
            path,
            "title",
            " · ".join(
                filter(
                    None,
                    (
                        link["relation"],
                        link["status"],
                        raw.get("producer_ref"),
                        raw.get("authority"),
                    ),
                )
            ),
        )

    for identity, (x, top, lines, status) in cards.items():
        item = by_id[identity]
        fill, stroke, role = PALETTE[item["role"]]
        svg_id = "node-" + sha256(identity.encode()).hexdigest()[:20]
        group = add(root, "g", id=svg_id, data_node_id=identity)
        details = item["details"]
        heading = details.get("source_label", role)
        add(
            group,
            "title",
            "\n".join(
                filter(
                    None,
                    (
                        heading,
                        item["label"],
                        status,
                        details.get("raw_excerpt"),
                        ", ".join(value["id"] for value in item["refs"]),
                    ),
                )
            ),
        )
        box_height = card_x[identity][2]
        uncertain = details.get("result_role") != "ACCEPTED_RCA" and any(
            part in UNCERTAIN for part in status.split(" · ")
        )
        add(
            group,
            "rect",
            x=x,
            y=top,
            width=CARD_WIDTH,
            height=box_height,
            rx=10,
            fill=fill,
            stroke=stroke,
            stroke_width=1.4,
            stroke_dasharray="6 4" if uncertain else "",
        )
        add(group, "text", role, x=x + 14, y=top + 23, class_="role")
        for idx, (label, kind) in enumerate(lines):
            add(group, "text", label, x=x + 14, y=top + 44 + 18 * idx, class_=kind)

    for idx, kind in enumerate(legend):
        color, dash, label = EDGE_STYLES[kind]
        x = 36 + (idx % 2) * 300
        top = y + (idx // 2) * 26
        add(
            root,
            "line",
            x1=x,
            x2=x + 32,
            y1=top,
            y2=top,
            stroke=color,
            stroke_width=1.6,
            stroke_dasharray=dash,
            marker_end=f"url(#arrow-{kind})",
        )
        add(root, "text", label, x=x + 42, y=top + 5, class_="legend")
    if note_lines:
        top = y + 26 * legend_rows + 8
        add(root, "line", x1=36, x2=width - 36, y1=top, y2=top, stroke="#D2DAE7")
        top += 25
        for lines in note_lines:
            for line in lines:
                add(root, "text", line, x=36, y=top, class_="notes")
                top += 21
    ET.indent(root)
    return ET.tostring(root, encoding="unicode") + "\n"


def port(links, identity):
    return CARD_WIDTH * (links.index(identity) + 1) / (len(links) + 1)


def add(parent, tag, value=None, **attributes):
    element = ET.SubElement(
        parent,
        tag,
        {
            (key.rstrip("_").replace("_", "-") if key != "viewBox" else key): xml_text(str(item))
            for key, item in attributes.items()
            if item != ""
        },
    )
    if value is not None:
        element.text = xml_text(value)
    return element


def render_topology_svg(view: dict) -> str:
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
        attrs = {"x": str(x), "y": str(y), "class": css}
        ET.SubElement(parent, "text", attrs).text = xml_text(value)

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

    text(svg, 32, 35, "Anthill Topology Pool", "heading")
    caption = f"{view['case_id']} · {view['node_count']} nodes · {len(view['relations'])} relations"
    text(svg, 32, 58, caption, "caption")
    text(svg, 32, 80, "Dashed = reported endpoint. Binding is shown separately. "
         "Recorded structure is not a verified traffic path.", "caption")
    y = 99
    for edge in view["relations"]:
        row = ET.SubElement(svg, "g")
        ET.SubElement(row, "title").text = xml_text(edge["title"])
        card(row, 32, y, **edge["source"])
        card(row, 758, y, **edge["target"])
        reported = edge["target"].get("reported", False)
        line = {"x1": "442", "x2": "757", "y1": str(y + 32), "y2": str(y + 32),
                "class": "link dashed" if reported else "link"}
        if edge["directed"]:
            line["marker-end"] = "url(#arrow)"
        ET.SubElement(row, "line", line)
        for i, label in enumerate(wrap(edge["label"], width=34, max_lines=2)):
            text(row, 454, y + 14 + i * 13, label, "kind")
        y += row_height

    isolated = view["isolated"]
    if isolated:
        text(svg, 32, y + 16, "Objects without a recorded relation", "caption")
        y += 24
        for i, node in enumerate(isolated):
            card(svg, 32 if i % 2 == 0 else 758, y + i // 2 * row_height, **node)
        y += (len(isolated) + 1) // 2 * row_height
    if not view["node_count"]:
        text(svg, 32, y + 16, "No topology objects were committed for this Case.", "caption")
        y += 30
    svg.attrib.update(width=str(width), height=str(y + 16), viewBox=f"0 0 {width} {y + 16}")
    return ET.tostring(svg, encoding="unicode") + "\n"



def cognition_svg_view(snapshot: dict) -> dict:
    graph = snapshot["cognition_graph"]
    nodes = []
    for row in graph["nodes"]:
        ref = row["ref"]
        locator = snapshot["material_locators"].get(ref, {})
        nodes.append({
            "id": ref, "role": row["kind"].upper(),
            "label": row.get("statement") or row.get("mechanism") or ref,
            "status": None,
            "details": {"source_label": locator["observation_id"]} if locator else {},
            "refs": [{"id": ref}],
        })
    visible = {node["id"] for node in nodes}
    edges = [
        {"id": f"relation-{index}", "relation": item["relation"],
         "source": item["source"]["ref"], "target": item["target"]["ref"],
         "original_edge": item, "status": None}
        for index, item in enumerate(graph["relations"])
        if item["source"]["ref"] in visible and item["target"]["ref"] in visible
    ]
    results = (snapshot.get("diagnosis_result") or {}).get("results", ())
    limitations = [
        {"kind": "unresolved_condition", "text": item} for result in results for item in result.get("unresolved", ())
    ]
    for relation in graph["relations"]:
        if relation["source"]["ref"] not in visible:
            limitations.append({
                "kind": "external_basis",
                "text": f"{relation['source']['ref']} · GROUNDS · {relation['target']['ref']}",
            })
    return {
        "nodes": nodes, "edges": edges, "run_id": snapshot["case_id"],
        "task_scope": snapshot["task_scope"], "limitations": limitations,
        "result_status": snapshot["status"],
    }
