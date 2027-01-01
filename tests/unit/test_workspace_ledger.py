import json
from types import SimpleNamespace

from anthill.host.harness import ledger_json
from anthill.host.topology_files import TopologyFiles


def test_ledger_reading_order_uses_current_topology_and_preserves_rows(tmp_path):
    topology = TopologyFiles(SimpleNamespace(base=tmp_path), None)
    topology.snapshot = object()
    topology.layers = {
        "l3": {"addresses": [{"address": "192.0.2.5", "device": "DEST"}]},
        "l2": {"lldp": [{"ports": [["DEST", "GE1"], ["PEER", "GE2"]]}]},
    }
    symptoms = [SimpleNamespace(description="From r-10 to 192.0.2.5.", object_hints=())]
    graph = SimpleNamespace(hypothesis_refs=())
    entries = [
        dict(device="A", status="PENDING", feature="TOPOLOGY", question="Check capture"),
        dict(device="B", status="PENDING", feature="OSPF", question="Check adjacency"),
        dict(device="C", status="PENDING", feature=None),
        dict(device="D", status="PENDING", feature=None),
        dict(device="D", status="PENDING", feature="L3", question="Check path",
             scope={"src_ip": "192.0.2.1", "dst_ip": "192.0.2.5"}),
        dict(device="DEST", status="PENDING", feature=None),
        dict(device="PEER", status="PENDING", feature=None),
        dict(device="R-1", status="UNRESOLVED", feature=None, note="缺口\n复核"),
        dict(device="R-1", status="PENDING", feature="BGP"),
        dict(device="R-10", status="INVESTIGATED", feature=None),
        dict(device="R-10", status="PENDING", feature="ARP"),
        dict(device="R-10", status="IRRELEVANT", feature="OSPF", question="Check peer"),
    ]
    original = json.dumps(entries)
    text = ledger_json(entries, symptoms, graph, topology)
    assert json.loads(text) == [entries[i] for i in (7, 1, 4, 10, 5, 3, 6, 0, 2, 8, 9, 11)]
    assert len(text.splitlines()) == len(entries) + 2
    assert json.dumps(entries) == original

    # Unavailable topology must not promote cached owners or neighbors.
    topology.snapshot = None
    plain = ledger_json(entries, symptoms, graph, None)
    assert ledger_json(entries, symptoms, graph, topology) == plain
    assert json.loads(plain) == [entries[i] for i in (7, 1, 4, 10, 3, 0, 2, 5, 6, 8, 9, 11)]
    assert json.loads(ledger_json([], symptoms, graph, None)) == []
