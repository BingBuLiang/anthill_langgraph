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
                ("read_observation", {
                    "observation": step["result"]["observation_id"],
                    "byte_range": [0, len(replay.captures[command])],
                })
                for step, command in zip(feedback_from_wire(ctx, body), (RIB, BRIEF), strict=True)
            ])
        if n == 3:
            rib, address = [step["result"]["material_ref"] for step in feedback_from_wire(ctx, body)]
            return response(
                ("record_topology", {
                    "sources": [address], "basis": "observed", "nodes": [{"id": CORE, "type": "device"}],
                }),
                ("record_topology", {
                    "sources": [rib], "basis": "inferred",
                    "relations": [{"source": CORE, "relation": "route_via", "target": "OTHER"}],
                }),
                ("record_topology", {
                    "sources": [address, "span:forged"], "basis": "observed",
                    "nodes": [{"id": "OTHER", "type": "device"}],
                }),
                ("record_topology", {
                    "sources": [rib], "basis": "observed",
                    "nodes": [{"id": CORE, "type": "device", "properties": {"route_seen": True}}],
                }),
            )
        if n == 4:
            independent, remote, forged, extra = [row["result"] for row in feedback_from_wire(ctx, body)]
            assert independent["status"] == extra["status"] == "UPDATED"
            assert remote["status"] == forged["status"] == "FAILED"
            [missing] = remote["errors"]
            assert missing["path"] == "relations[0].target" and missing["code"] == "MISSING_ENDPOINT"
            assert "OTHER" in missing["detail"]
            [source] = forged["errors"]
            assert source["path"] == "sources[1]" and source["code"] == "SOURCE_UNAVAILABLE"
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
