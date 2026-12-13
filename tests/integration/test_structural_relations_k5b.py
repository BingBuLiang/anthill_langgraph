"""K5-B relation semantics through the actual SDK on immutable Retest Run 01 bytes."""
from native_tool_fixture import stored_material
from types import SimpleNamespace

import httpx
import openai
from gda_fixtures import sdk_feedback
from test_k5_a_r_handoff import CLIENT, GATEWAY, NEIGHBOR, RETEST_ARCHIVE, RETEST_READS, SERVER, VRRP, exact_run01_captures
from test_structural_assertions_k4 import (
    CORE, OFFLINE_ORIGIN, Q37, QUOTAS, ROOT, ReplayOnly, ScriptedProvider,
    assert_committed_reads, canonical_interface, collect_windows, locus, native_aggregate,
    observe, open_edges, open_relation, receipt,
)

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.paths import PathResult
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment


async def test_k5b_relation_meaning_and_field_owners_with_retest_bytes(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    reads = RETEST_READS
    replay = ReplayOnly(question=37, devices=tuple(p.name for p in Q37.iterdir() if p.is_dir()),
                        envelopes=exact_run01_captures(RETEST_ARCHIVE, reads))
    store = SQLiteDomainStore(tmp_path / "k5b-semantics.sqlite")
    windows = {}
    client = locus(CLIENT, "interface", "eth0")
    server = locus(SERVER, "interface", "eth0")
    service = locus(CORE, "interface", "Vlanif110")
    saved_refs = {}

    def relate(subject, label, target, refs, **attrs):
        value = open_relation(subject, label, target, refs,
                              "The cited samples support this bounded report on the specified endpoints.")
        return value | {"attributes": attrs} if attrs else value

    def structure(*items):
        return [("structure_update", {"assertions": list(items)})]

    def expect(wire, prior, outcomes):
        _, response = native_aggregate(wire, expected_id=f"k4-scoping-{prior}-0")
        assert [(value["outcome"], value.get("code")) for value in response["results"]] == outcomes
        return response["results"]

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, windows)
        if turn in (1, 2):
            return [observe(*key) for key in reads[(turn - 1) * 4:turn * 4]]
        route, neighbor, owner, server_route, server_neighbor = (
            receipt(windows, *key) for key in
            ((CLIENT, "ip route"), (CLIENT, NEIGHBOR), (CORE, VRRP), (SERVER, "ip route"), (SERVER, NEIGHBOR))
        )
        saved_refs.update(route=route, neighbor=neighbor, owner=owner, server_route=server_route,
                          server_neighbor=server_neighbor)
        full = [route, neighbor, owner]
        if turn == 3:
            return structure(
                relate(client, "default_gateway_via", service, full,
                       virtual_ip="10.1.110.254", virtual_mac="00:00:5e:00:01:05", vrid=5),
                relate(client, GATEWAY, service, full,
                       via_vip="10.1.110.254", virtual_mac="0000-5e00-0105", vrid="5"),
                relate(SERVER, "default_gateway_via", server, [server_route, server_neighbor],
                       next_hop="114.114.114.254", next_hop_mac="38:1f:00:11:12:00"),
                relate(client, "next_hop_is", service, full),
            )
        if turn == 4:
            rows = expect(wire, 3, [
                ("WRITTEN", None), ("ALREADY_EXISTS", None), ("WRITTEN", None),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_NEXT_HOP_OWNER_REQUIRED"),
            ])
            assert rows[0]["refs"] == rows[1]["refs"]
            assert rows[0]["basis_indices"] == [0, 1, 2]
            assert rows[2]["basis_indices"] == [0, 1]
            return structure(
                relate(client, "default_gateway_via", service, [neighbor, owner], vrid=5),
                relate(client, "default_gateway_via", service, [route, owner], vrid=5),
                relate(client, "default_gateway_via", service, [route, neighbor], vrid=5),
                relate(client, "physical_link", service, full),
            )
        if turn == 5:
            expect(wire, 4, [
                ("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_DEFAULT_ROUTE_REQUIRED"),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_NEIGHBOR_REQUIRED"),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_VRRP_REQUIRED"),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_RULE_NO_MATCH"),
            ])
            return structure(
                relate(client, "default_gateway_via", service, full, via_vip="10.1.110.253"),
                relate(client, "default_gateway_via", service, [route]),
                relate(client, "observed_neighbor_corroboration", service, full, match_basis="bounded samples"),
                relate(client, "sample_association", service, full, virtual_ip="10.1.110.254"),
            )
        if turn == 6:
            expect(wire, 5, [
                ("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_VALUE_MISMATCH"),
                ("INVALID_RELATION", "STRUCTURAL_GATEWAY_MEANING_AMBIGUOUS"),
                ("WRITTEN", None), ("INVALID_ARGUMENTS", "STRUCTURAL_RELATION_ATTRIBUTE_SCOPE"),
            ])
            return [("explore", {"mode": "GET_RELATIONS", "relation_type": "open:observed_neighbor_corroboration"})]
        [tool_result] = sdk_feedback(wire["messages"]).values()
        feedback = tool_result["evidence_access_feedback"]
        if turn == 7:
            assert open_edges(feedback, "observed_neighbor_corroboration")
            return [("explore", {"mode": "FIND_PATH", "path_query": {
                "kind": "STRUCTURAL", "start": canonical_interface(CLIENT, "eth0"),
                "target": canonical_interface(CORE, "Vlanif110"),
            }})]
        assert turn == 8
        path = PathResult.model_validate(feedback["path_result"])
        assert path.completeness != "COMPLETE" and not any(path.reaches_target for path in path.paths)
        return [("handoff", {"sufficiency": "PARTIAL", "unresolved": ["Remote next-hop ownership needs its own evidence."]})]

    provider = ScriptedProvider(reply)
    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    result = await _diagnose(
        SimpleNamespace(model="fixture"), CTBenchCase.load(Q37.parent / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "offline-k5-b-assertion-semantics", "OPENAI_BASE_URL": OFFLINE_ORIGIN,
                "ANTHILL_DEEPSEEK_THINKING": "false"},
        CTBenchEnvironment.from_captures(replay, 37, Q37), "case:ctbench-q37:k5-b-semantics-",
        quotas=QUOTAS, scoping_only=True,
    )
    provider.require_transport_evidence(result)
    assert provider.turns == {"scoping": 8}
    assert replay.calls == list(reads)
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
    [gateway] = [edge for edge in graph.edges.values() if edge.relation_label == "open:" + GATEWAY]
    [egress] = [edge for edge in graph.edges.values() if edge.relation_label == "open:default_route_egress"]
    [unknown] = [edge for edge in graph.edges.values() if edge.relation_label == "open:observed_neighbor_corroboration"]
    assert gateway.attributes == {"open:via_vip": "10.1.110.254", "open:virtual_mac": "00:00:5e:00:01:05",
                                  "open:vrid": 5}
    assert graph.nodes[gateway.target].object.identity == {"device": CORE, "name": "Vlanif110"}
    assert "open:via_vip" not in graph.nodes[gateway.target].attributes
    index = stored_material(store, result.case_id)
    saved_refs = {k: index[ref] for k, ref in saved_refs.items()}
    assert set(gateway.sources[0].refs) == {saved_refs[k] for k in ("route", "neighbor", "owner")}
    assert set(gateway.attribute_sources["open:virtual_mac"][0].refs) == {
        saved_refs[k] for k in ("neighbor", "owner")
    }
    assert set(gateway.attribute_sources["open:vrid"][0].refs) == {saved_refs["owner"]}
    assert egress.attributes == {"open:next_hop": "114.114.114.254", "open:next_hop_mac": "38:1f:00:11:12:00"}
    assert all(edge.relation_type == "OPEN" for edge in (gateway, egress, unknown))
    assert gateway.sources[0].validation.rule == "cli_default_gateway_is:v1"
    assert egress.sources[0].validation.rule == "cli_default_route_egress:v1"
    assert unknown.sources[0].validation is None
