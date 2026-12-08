"""Adapt the terminal E–C–H projection to SVG display attributes."""

def cognition_svg_view(snapshot: dict) -> dict:
    graph = snapshot["cognition_graph"]
    nodes = []
    for row in graph["nodes"]:
        ref = row["ref"]
        evaluations = sorted({item["status"] for item in row.get("evaluations", ())})
        locator = snapshot["material_locators"].get(ref, {})
        nodes.append({
            "id": ref, "role": row["kind"].upper(),
            "label": row.get("statement") or row.get("mechanism") or ref,
            "status": row.get("status") or " / ".join(evaluations),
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
    proposal = (snapshot.get("diagnosis_result") or {}).get("proposal", {})
    limitations = [
        {"kind": "unresolved_condition", "text": item} for item in proposal.get("unresolved", ())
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
