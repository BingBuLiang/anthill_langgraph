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
        turns.append(ctx)
        n = len(turns)
        if n == 1:
            return response(read(RIB), read(BRIEF))
        if n == 2:
            return response(*[
                ("restore_evidence", {"observation_ids": [step["result"]["observation_id"]]})
                for step in ctx["workbench"]["feedback"]
            ])
        if n == 3:
            rib, address = [step["result"]["material_ref"] for step in ctx["workbench"]["feedback"]]
            return response(("assert_structure", {"assertions": [
                {"subject": f"{CORE} interface Vlanif110", "basis_refs": [address]},
                {"subject": f"{CORE} interface Vlanif110", "relation": "default_route_next_hop",
                 "target": "OTHER interface eth0", "basis_refs": [rib]},
                {"subject": f"{CORE} interface Vlanif110", "basis_refs": ["span:forged"]},
            ]}))
        if n == 4:
            [feedback] = ctx["workbench"]["feedback"]
            independent, remote, forged = feedback["result"]["assertions"]
            assert independent["outcome"] == "ALREADY_EXISTS", independent
            assert remote["outcome"] not in {"WRITTEN", "ALREADY_EXISTS"}
            assert forged["outcome"] == "SOURCE_NOT_AUTHORIZED"
            assert "span:forged" not in str(ctx)
        return response(WAIT)

    result, store, _ = await diagnose(
        tmp_path, monkeypatch, replay.environment(), scenario(), provider,
    )
    assert replay.calls == [RIB, BRIEF] and len(turns) >= 4
    with store.transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
        assert any(edge.relation_type == "ROUTE_NEXT_HOP" for edge in topology.edges.values())
        assert not any(edge.relation_type == "REFERENCE_BINDING"
                       for edge in topology.edges.values())
        assert not any(node.object.identity.get("device") == "OTHER"
                       for node in topology.nodes.values())
