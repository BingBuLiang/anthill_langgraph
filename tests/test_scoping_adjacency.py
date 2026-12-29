import json
import random
import runpy
import unittest
from copy import deepcopy
from pathlib import Path

from anthill.context.scoping_adjacency import render_yaml, scoping_adjacency


def graph(ids, pairs):
    return dict(scope="case_authorized", nodes=[dict(id=i, type="device") for i in ids],
                edges=[dict(id=str(n), source=a, relation="physical_link", target=b)
                       for n, (a, b) in enumerate(pairs)])


def recover(view):
    ids, edges = [], []
    for component in view["components"]:
        for node in component["members"]:
            ids.append(node["id"])
            for rel, entries in node["neighbors"].items():
                for entry in entries:
                    if entry["at"] != "target":
                        edges.append((entry["edge"], node["id"], rel, entry["peer"]))
    return sorted(ids), sorted(edges)


class Projection(unittest.TestCase):
    def check_graph(self, g, **kwargs):
        before = deepcopy(g)
        result = scoping_adjacency(g, **kwargs)
        self.assertEqual(g, before)
        self.assertEqual(recover(json.loads(json.dumps(result))),
                         (sorted(n["id"] for n in g["nodes"]),
                          sorted((e["id"], e["source"], e["relation"], e["target"])
                                 for e in g["edges"])))
        return result

    def test_empty(self):
        self.assertEqual(self.check_graph(graph([], []))["components"], [])

    def test_cycle_parallel_self_disconnected(self):
        g = graph("ABCDE", ["AB", "BA", "AB", "BC", "CA", "CC"])
        self.assertEqual(len(self.check_graph(g)["components"]), 3)

    def test_focus(self):
        g = graph("ABCD", ["AB", "BC"])
        f = {"nodes": [dict(g["nodes"][2], properties={"port": "P1"})],
             "edges": [dict(g["edges"][1], supports=["E1"])]}
        root = self.check_graph(g, focus=f)["components"][0]["members"][0]
        self.assertEqual(root["id"], "C")
        self.assertEqual(root["detail"]["properties"]["port"], "P1")
        branch = root["neighbors"]["physical_link"][0]
        self.assertEqual(branch["at"], "target")
        v = self.check_graph(g, focus=f)
        self.assertEqual(json.dumps(v).count("E1"), 1)
        self.assertEqual(json.dumps(v).count("P1"), 1)
        self.assertNotIn("detail", json.dumps(scoping_adjacency(g)))

    def test_visibility(self):
        with self.assertRaises(ValueError):
            scoping_adjacency(graph("A", []), graph("B", []))
        with self.assertRaises(ValueError):
            scoping_adjacency(graph("A", ["AB"]))

    def test_long_chain(self):
        ids = list(map(str, range(3000)))
        self.check_graph(graph(ids, zip(ids, ids[1:], strict=False)), source="0")

    def test_shuffle(self):
        rng = random.Random(7)
        for n in range(1, 101):
            ids = list(map(str, range(n)))
            g = graph(ids, [rng.choices(ids, k=2) for _ in range(n * 3)])
            view = self.check_graph(g)
            rng.shuffle(g["nodes"])
            rng.shuffle(g["edges"])
            self.assertEqual(view, scoping_adjacency(g))

    def test_correction(self):
        g = graph("ABC", ["AB"])
        old = self.check_graph(g)
        g["edges"][0]["target"] = "C"
        self.assertNotEqual(old, self.check_graph(g))

    def test_demo(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        q = runpy.run_path(str(examples / "scoping_q37.py"))
        g = q["overview"]
        view = self.check_graph(g, source=q["A"])
        rows = view["components"][0]["members"]
        self.assertEqual([r["id"] for r in rows],
                         [q[k] for k in "A AP AG C1 C2 F1 F2 GW ISP END".split()])
        self.assertEqual([x["edge"] for x in rows[6]["neighbors"]["physical_link"]],
                         ["e3", "e11", "e8"])
        sides = [(x["edge"], x["at"]) for row in rows for entries in row["neighbors"].values()
                 for x in entries]
        self.assertCountEqual(sides, [(f"e{i}", s) for i in range(1, 14)
                                      for s in ("source", "target")])
        try:
            import yaml
        except ImportError:
            self.skipTest("install PyYAML for optional renderer")
        self.assertEqual(yaml.safe_load(render_yaml(view)), view)
        self.assertEqual(yaml.safe_load((examples / "Q37_expected.yaml").read_text()), view)

    def test_root(self):
        g = graph(["FW_1", "FW_10"], [("FW_1", "FW_10")])
        v = scoping_adjacency(g, source="hidden", question="从FW_10访问FW_1")
        self.assertEqual(v["root_basis"], "question_mention")
        self.assertEqual(v["components"][0]["root"], "FW_10")
        self.assertNotIn("hidden", json.dumps(v))
        self.assertEqual(scoping_adjacency(g, source="FW_1", question="FW_10")
                         ["components"][0]["root"], "FW_1")

    def test_route_does_not_shortcut(self):
        g = graph("ABC", ["AB", "BC"])
        g["edges"][1]["relation"] = "routes_via"
        self.assertEqual(len(self.check_graph(g)["components"]), 2)

    def test_stale_focus(self):
        with self.assertRaises(ValueError):
            scoping_adjacency(graph("AB", ["AB"]), graph("AB", ["BA"]))


if __name__ == "__main__":
    unittest.main()
