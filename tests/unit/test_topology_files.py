import json
from types import SimpleNamespace

from anthill.host.topology_files import TopologyFiles


def test_topology_records_are_individually_searchable(tmp_path):
    topology = TopologyFiles(SimpleNamespace(base=tmp_path), None)
    refs = [{"observation_id": "O1", "line_range": [[1, 3], [7, 8]]}]
    node = {"id": "核心", "description": 'a "quoted"\nline'}
    edge = {"source": "核心", "target": "B", "observation_refs": refs}
    relation = dict(
        source=["ACCESS-PC-01", "device", "ACCESS-PC-01"],
        target=["ACCESS-PC-01", "interface", "Vlanif10"],
        relation="has_interface",
        observation_refs=refs,
    )
    route = {"prefix": "10.0.0.0/8", "observation_refs": refs}
    observation = {"device": "核心", "command": "display ip routing-table", "path": None}
    cases = {
        "physical": (dict(nodes=[node, {"id": "B"}], edges=[edge]), [node, {"id": "B"}, edge]),
        "l2": (dict(lldp=[edge], vlans={"10": [edge], "20": []}), [edge, edge]),
        "l3": (
            dict(
                routes=[route],
                vrfs={"vpn1": dict(addresses=[node], routes=[route], gaps=[])},
                vrrp_lookups={"10.1.1.1": [edge]},
            ),
            [route, node, route, edge],
        ),
        "functional": (
            dict(snapshot="s", captures=1, excluded=0, rows=[relation]),
            [relation],
        ),
        "observation_index": (dict(snapshot_id="s", observations={"O1": observation}), []),
    }
    compact = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
    for name, (data, records) in cases.items():
        topology._write(name, data)
        text = (tmp_path / "topology" / f"{name}.json").read_text()
        assert json.loads(text) == data
        lines = [line.removesuffix(",") for line in text.split("\n")]
        assert [line for line in lines if line.startswith('{"')] == list(map(compact, records))
        if name == "observation_index":
            assert '"O1":' + compact(observation) in lines
