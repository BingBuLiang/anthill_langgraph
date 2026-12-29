"""Export the SDK captures from test_topology_projection_q37, never send requests."""

import json
import re
import sys
from pathlib import Path

import tiktoken
import yaml

from anthill.context.scoping_adjacency import render_yaml, scoping_adjacency

ARCHIVE = Path(".anthill/ctbench/20261229-110626-Q37-openai/sdk")
ENC = tiktoken.get_encoding("o200k_base")


def stats(view, compact=False):
    encoded = json.dumps(view, ensure_ascii=False, separators=(",", ":") if compact else None)
    nodes = view.get("nodes") or [m for c in view.get("components", []) for m in c["members"]]
    incidents = [n for m in nodes for group in m.get("neighbors", {}).values() for n in group]
    edges = {e["id"] for e in view.get("edges", [])} | {e["edge"] for e in incidents}
    refs = re.findall(r'"(E[0-9]+)"', encoded)
    repeats = 0
    for node in nodes:
        seen = set()
        for item in node.get("properties", {}).get("observed_features", []):
            key = json.dumps({k: v for k, v in item.items() if k not in {"value", "values"}},
                             sort_keys=True)
            repeats += int(key in seen)
            seen.add(key)
    return dict(bytes=len(encoded.encode()), o200k_base=len(ENC.encode(encoded)),
                nodes=len(nodes), edges=len(edges), incidents=len(incidents),
                repeated_feature_metadata=repeats, repeated_evidence=len(refs) - len(set(refs)))


def export(captures, dest):
    def context(wire):
        return json.loads(wire["messages"][-1]["content"])

    report = {}
    for name, n in [("scoping", 19), ("gda", 20), ("gda23", 23), ("hva", 24), ("query", None)]:
        wire = json.loads((captures / f"{name}.json").read_bytes())
        if n:
            prior = context(json.loads((ARCHIVE / f"{n:04}-request.json").read_bytes())["body"])
            before = prior["projection"]["topology"]
            if name == "scoping":
                report["scoping_archived"] = stats(before)
                before = scoping_adjacency(before, question=prior["task"])
            after = context(wire)["projection"]["topology"]
        else:
            before = json.loads((captures / "raw-query.json").read_bytes())
            after = json.loads(wire["messages"][-2]["content"])
        report[name] = {"before": stats(before, not n), "after": stats(after, not n)}
        (dest / f"{name}.json").write_text(json.dumps(after, ensure_ascii=False, indent=2) + "\n")
        rendered = render_yaml(after)
        assert yaml.safe_load(rendered) == after
        (dest / f"{name}.yaml").write_text(rendered)
    (dest / "metrics.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    export(Path(sys.argv[1]), Path(__file__).parent)
