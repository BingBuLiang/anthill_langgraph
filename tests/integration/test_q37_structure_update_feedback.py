"""One cited RIB row cannot verify remote ownership or consume an unbound receipt."""

from test_interaction_c0_native_wire import diagnose, response
from test_k5_b_vrrp_locator import CORE, CapturedRead, read, scenario
from test_runtime_evaluation import WAIT

RIB = "display ip routing-table"
BRIEF = "display ip interface brief"


async def test_real_capture_mixed_assertions_preserve_only_independent_facts(tmp_path, monkeypatch):
    replay = CapturedRead([RIB, BRIEF])
    turns = []

    async def provider(body, ctx):
        from test_runtime_evaluation import feedback_from_wire
        turns.append(ctx)
        n = len(turns)
        if n == 1:
            return response(read(RIB), read(BRIEF))
        if n == 2:
            return response(*[
                ("restore_evidence", {"observation_id": step["result"]["observation_id"]})
                for step in feedback_from_wire(ctx, body)
            ])
        if n == 3:
            rib, address = [step["result"]["material_ref"] for step in feedback_from_wire(ctx, body)]
            return response(("assert_structure", {"operations": [
                {"id": CORE, "type": "device", "sources": [address], "basis": "observed"},
                {"source": CORE, "relation": "route_via", "target": "OTHER",
                 "sources": [rib], "basis": "inferred"},
                {"id": "OTHER", "type": "device",
                 "sources": [address, "span:forged"], "basis": "observed"},
                {"id": CORE, "type": "device", "properties": {"route_seen": True},
                 "sources": [rib], "basis": "observed"},
            ]}))
        if n == 4:
            [feedback] = feedback_from_wire(ctx, body)
            independent, remote, forged, extra = feedback["result"]["operations"]
            assert independent["ok"] and extra["ok"]
            assert remote["missing"] == ["OTHER"] and not forged["ok"]
            assert "span:forged" not in str(ctx)
        return response(WAIT)

    result, store, _ = await diagnose(
        tmp_path, monkeypatch, replay.environment(), scenario(), provider,
    )
    assert replay.calls == [RIB, BRIEF] and len(turns) >= 4
    with store.transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
        assert not topology.edges
        node = topology.nodes[CORE]
        assert node.id == CORE and node.properties["route_seen"][0].value is True
