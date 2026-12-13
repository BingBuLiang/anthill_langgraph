"""K5-A-R R2/R5: scoped proposition checks on original Q37 bytes via the actual SDK."""
from native_tool_fixture import stored_material
from native_tool_fixture import scoping_handoff
from types import SimpleNamespace

import httpx
import openai
from test_k5_a_r_handoff import CLIENT, GATEWAY, NEIGHBOR, SERVER, VRRP, exact_run01_captures
from test_structural_assertions_k4 import (
    CORE, CORE_RIB, OFFLINE_ORIGIN, Q37, QUOTAS, RIB, ROOT,
    ReplayOnly, ScriptedProvider, assert_committed_reads, collect_windows, locus,
    native_aggregate, observe, open_relation, receipt,
)

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment

AGG = "AGG_SW_01"
CLIENT_V4 = "10.1.110.245/24"
CLIENT_V6 = "fe80::70ce:80ff:fe99:136b/64"
CASE_ID = "case:ctbench-q37:k5-a-r-propositions-"


def attribute(subject, key, value, cite, reason=None):
    return {"subject": subject, "attributes": {key: value}, "basis_refs": [cite],
            **({"reason": reason} if reason else {})}


async def test_r2_r5_actual_q37_wire_address_members_vrrp_and_negative_scope(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    reads = (
        (CLIENT, "ip addr"), (CLIENT, "ip route"), (SERVER, "ip addr"), (SERVER, "ip route"),
        (CORE, VRRP), (CORE, RIB), (CLIENT, NEIGHBOR), (AGG, VRRP),
    )
    available = exact_run01_captures() | {(CORE, RIB): CORE_RIB.body()}
    replay = ReplayOnly(question=37, devices=tuple(p.name for p in Q37.iterdir() if p.is_dir()),
                        envelopes={key: available[key] for key in reads})
    store = SQLiteDomainStore(tmp_path / "k5-a-r-r2-r5.sqlite3")
    collected = {}
    client = locus(CLIENT, "interface", "eth0")
    core = locus(CORE, "interface", "Vlanif110")

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, collected)
        if turn == 1:
            return [observe(*key) for key in reads[:4]]
        ca, sa = (receipt(collected, dev, "ip addr") for dev in (CLIENT, SERVER))
        if turn == 2:
            return [("structure_update", {"assertions": [
                attribute(client, "ip_address", CLIENT_V4, ca),
                attribute(client, "ip_addresses", [CLIENT_V4, CLIENT_V6], ca),
                attribute(client, "ip_addresses", ["10.1.111.245/24"], ca),
                attribute(client, "ip_address", CLIENT_V4, sa),
            ]})]
        if turn == 3:
            _, response = native_aggregate(wire, expected_id="k4-scoping-2-0")
            assert [(r["outcome"], r.get("code")) for r in response["results"]] == [
                ("ALREADY_EXISTS", None), ("ALREADY_EXISTS", None),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_IP_ADDRESS_VALUE_MISMATCH"),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_OWNER_BASIS"),
            ]
            return [observe(*key) for key in reads[4:]]
        owner, rib, arp, agg = (receipt(collected, *key) for key in reads[4:])
        if turn == 4:
            def vr(attrs, ref=owner):
                return {"subject": core, "attributes": attrs, "basis_refs": [ref]}

            return [("structure_update", {"assertions": [
                vr({"vrrp_vrid": 5, "vrrp_state": "mAsTeR", "vrrp_virtual_ip": "10.1.110.254"}),
                vr({"vrrp_vrid": 6, "vrrp_state": "Master"}),
                vr({"vrrp_state": "Master"}, rib),
                vr({"vrrp_state": "Backup"}),
            ]})]
        route = receipt(collected, CLIENT, "ip route")
        if turn == 5:
            _, response = native_aggregate(wire, expected_id="k4-scoping-4-0")
            assert [(r["outcome"], r.get("code")) for r in response["results"]] == [
                ("ALREADY_EXISTS", None), ("AMBIGUOUS_SUBJECT", "STRUCTURAL_VRRP_IDENTITY_MISMATCH"),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_VRRP_SOURCE_REQUIRED"),
                ("INSUFFICIENT_BASIS", "STRUCTURAL_VRRP_VALUE_MISMATCH"),
            ]
            return [("structure_update", {"assertions": [
                open_relation(client, GATEWAY, core, [arp, owner], "The scoped VRRP service is reported."),
                open_relation(client, GATEWAY, core, [route, owner], "The scoped VRRP service is reported."),
                attribute(AGG, "vrrp_configured", False, agg, "Local CLI reports no configured VRRP."),
                attribute(AGG, "vrrp_note", "VRRP4 is not configured.", agg),
            ]})]
        assert turn == 6
        _, response = native_aggregate(wire, expected_id="k4-scoping-5-0")
        assert [(r["outcome"], r.get("code")) for r in response["results"]] == [
            ("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_DEFAULT_ROUTE_REQUIRED"),
            ("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_NEIGHBOR_REQUIRED"),
            ("INSUFFICIENT_BASIS", "STRUCTURAL_DEVICE_NEGATIVE_COVERAGE"),
            ("WRITTEN", None),
        ]
        return [("handoff", scoping_handoff(("Service ownership needs bounded evidence.", "An association is not a proven owner.")))]

    provider = ScriptedProvider(reply)
    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    result = await _diagnose(
        SimpleNamespace(model="fixture"), CTBenchCase.load(Q37.parent / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "offline-k5-a-r-r2-r5", "OPENAI_BASE_URL": OFFLINE_ORIGIN,
                "ANTHILL_DEEPSEEK_THINKING": "false"},
        CTBenchEnvironment.from_captures(replay, 37, Q37), CASE_ID, quotas=QUOTAS, scoping_only=True,
    )
    provider.require_transport_evidence(result)
    assert provider.turns == {"scoping": 6} and replay.calls == list(reads)
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
    [node] = [n for n in graph.nodes.values() if n.object.identity == {"device": CLIENT, "name": "eth0"}]
    assert {a["address"] for a in node.attributes["ip_addresses"]} == {CLIENT_V4, CLIENT_V6}
    assert not any(edge.relation_label == f"open:{GATEWAY}" for edge in graph.edges.values())
    [device] = [n for n in graph.nodes.values() if n.object.identity == {"device": AGG}]
    assert device.attributes.get("open:vrrp_note") == "VRRP4 is not configured."
    assert "open:vrrp_configured" not in device.attributes


async def test_p22_open_route_mirrors_and_two_sided_interpretation(tmp_path, monkeypatch):
    """The same production batch can reject mirrors and persist a genuinely open relation."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    from test_structural_assertions_k4 import synthetic_body

    reads = [(CLIENT, "ip route"), (CORE, VRRP)]
    devices = {p.name.upper(): p for p in Q37.iterdir() if p.is_dir()}
    # Real CTBench text; only the local HTTP envelope is a fixture.
    envelopes = {(d, cmd): synthetic_body(devices[d].name, cmd,
                 (devices[d] / (cmd.replace(" ", "_") + ".txt")).read_bytes().decode())
                 for d, cmd in reads}
    replay = ReplayOnly(question=37, devices=tuple(p.name for p in devices.values()), envelopes=envelopes)
    store = SQLiteDomainStore(tmp_path / "p22.sqlite3")
    received, citations = {}, []
    client = locus(CLIENT, "interface", "eth0")
    reason = "The local default route and the separate first-hop service report motivate an interpretation."

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, received)
        if turn == 1:
            return [observe(*key) for key in reads]
        local, peer = [receipt(received, *k) for k in reads]
        if turn == 2:
            citations.extend((local, peer))
            return [("structure_update", {"assertions": [
                attribute(CLIENT, "default_route_next_hop", "10.1.110.254", local, reason),
                attribute(CLIENT, "has_route_to_192_0_2_1", False, local, reason),
                dict(attribute(client, "gateway_owner", CORE, local, reason), basis_refs=[local, peer]),
                dict(open_relation(CLIENT, "shares_reported_service_context", CORE, [local, peer], reason),
                     attributes={"interpretation_scope": "local reports only"}),
            ]})]
        if turn == 3:
            _, response = native_aggregate(wire, expected_id="k4-scoping-2-0")
            assert [x.get("code") for x in response["results"]] == [
                "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY", "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY",
                "STRUCTURAL_GATEWAY_RELATION_REQUIRED", None,
            ]
            assert response["results"][3]["assurance"] == "GROUNDED_INTERPRETATION"
            assert response["results"][3]["basis_indices"] == [0, 1]
            return [("structure_update", {"assertions": [
                dict(attribute(client, "service_interpretation", "peer-dependent", local, reason),
                     basis_refs=[local, peer]),
            ]})]
        assert turn == 4
        _, response = native_aggregate(wire, expected_id="k4-scoping-3-0")
        assert response["results"][0]["code"] == "STRUCTURAL_OPEN_REMOTE_SUBJECT_REQUIRED"
        return [("handoff", scoping_handoff(("Actual flow was not observed.", "A route report does not establish actual forwarding.")))]

    provider = ScriptedProvider(reply)
    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    result = await _diagnose(
        SimpleNamespace(model="fixture"), CTBenchCase.load(Q37.parent / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "offline-open", "OPENAI_BASE_URL": OFFLINE_ORIGIN,
                "ANTHILL_DEEPSEEK_THINKING": "false"},
        CTBenchEnvironment.from_captures(replay, 37, Q37), "case:p22-open-", quotas=QUOTAS, scoping_only=True,
    )
    provider.require_transport_evidence(result)
    assert replay.calls == reads
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
    [association] = [e for e in graph.edges.values() if e.relation_label == "open:shares_reported_service_context"]
    index = stored_material(store, result.case_id)
    for sources in (association.sources, association.attribute_sources["open:interpretation_scope"]):
        assert {x for source in sources for x in source.refs} == {index[ref] for ref in citations}
        assert all(source.validation is None for source in sources)
    forbidden = {"open:default_route_next_hop", "open:gateway_owner", "open:has_route_to_192_0_2_1",
                 "open:service_interpretation"}
    assert all(forbidden.isdisjoint(n.attributes) for n in graph.nodes.values())
