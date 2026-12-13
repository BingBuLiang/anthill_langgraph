"""R1/R3 use real native SDK HTTP with an already-authorized static capture."""

from native_tool_fixture import scoping_handoff
import json

import pytest
import test_runtime_p01 as runtime

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from anthill.ctbench.session import CTBenchEnvironment
from gda_fixtures import sdk_feedback
from test_structural_assertions_k4 import (
    CORE,
    CORE_RIB,
    QUOTAS,
    RIB,
    ReplayOnly,
    ScriptedProvider,
    assert_committed_reads,
    collect_windows,
    observe,
    receipt,
)


async def test_actual_native_validation_feedback_and_parser_reuse(tmp_path, monkeypatch):
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes={(CORE, RIB): CORE_RIB.body()})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (RIB,)}))
    privately_supplied_key = "private-K5_R1/interface.10.0.0.0"
    received = {}
    update_ref = None
    parser_feedback = None
    actual_mixed = None

    def oversized(valid, count):
        return "structure_update", {"assertions": [valid] * count}

    def reply(role, turn, wire):
        nonlocal update_ref, parser_feedback, actual_mixed
        assert role == "scoping"
        collect_windows(wire, received)
        current = sdk_feedback(wire["messages"])
        call_id = f"k4-scoping-{turn - 1}-"
        if turn == 1:
            return [observe(CORE, RIB)]
        valid = {
            "subject": f"{CORE} interface Vlanif202",
            "attributes": {"reported_route": {
                "prefix": "0.0.0.0/0", "next_hop": "10.1.200.5", "interface": "Vlanif202",
            }},
            "basis_refs": [receipt(received, CORE, RIB)],
        }
        if turn == 2:
            parser_feedback = current[f"{call_id}0"]["committed_parser_updates"]
            edges = parser_feedback["edges"]
            assert 0 < len(edges["examples"]) <= 4
            assert all(set(row) == {"id", "category", "fields"} for row in edges["examples"])
            sample = next(row for row in edges["examples"] if row["category"] == "ROUTE_NEXT_HOP")
            update_ref = sample["id"]
            assert edges["query"] == {
                "tool": "explore", "mode": "GET_RELATION_DETAIL", "ref_field": "relation_ref",
            }
            assert all(secret not in json.dumps(edges) for secret in (
                "10.1.200.5", "cli-topology-v1:", "producer", "locators",
            ))
            return [oversized(valid, 6), ("explore", {
                "mode": "GET_RELATION_DETAIL", "relation_ref": update_ref,
            })]
        if turn in {3, 4, 5}:
            result = current[f"{call_id}0"]
            count = {3: 6, 4: 7, 5: 0}[turn]
            assert result["status"] == "REJECTED" and result["code"] == "INVALID_TOOL_ARGUMENTS"
            assert result["executed"] is False and result["assertions_executed"] == 0
            assert (result["assertions_supplied"], result["min_assertions"], result["max_assertions"]) == (
                count, 1, 4,
            )
            [issue] = result["detail"]
            assert issue["field_path"] == "assertions"
            assert issue["constraint"] == ("max_length=4" if count else "min_length=1")
            if turn == 3:
                asked = current[f"{call_id}1"]["evidence_access_feedback"]
                assert asked["status"] == "OK" and [row["id"] for row in asked["edges"]] == [update_ref]
                return [oversized(valid, 7)]
            if turn == 4:
                return [oversized(valid, 0)]
            actual_mixed = [valid, {**valid, "attributes": {privately_supplied_key: "opaque-value"}}]
            actual_mixed.append({**valid, "basis_refs": ["E999999"]})
            return [("structure_update", {"assertions": actual_mixed})]
        assert turn == 6
        result = current[f"{call_id}0"]
        assert result["status"] == "PARTIAL"
        require, invalid, missing = result["results"]
        assert missing["index"] == 2 and missing["code"] == "REFERENCE_NOT_FOUND"
        assert missing["field_path"] == "basis_refs[0]"
        assert "E999999" in missing["detail"] and "visible references" in missing["detail"]
        assert require["index"] == 0 and require["outcome"] == "ALREADY_EXISTS"
        assert require["assurance"] == "DETERMINISTIC"
        assert invalid["index"] == 1 and invalid["outcome"] == "INVALID_ARGUMENTS"
        assert invalid["field_path"] == "assertions[1].attributes.<key>"
        assert "1–64 characters" in invalid["detail"] and "attribute value, not in a key" in invalid["detail"]
        assert privately_supplied_key not in json.dumps(result) and "opaque-value" not in json.dumps(result)
        previous = {
            msg["tool_call_id"]: json.loads(msg["content"])
            for msg in wire["messages"] if msg["role"] == "tool"
        }
        assert previous["k4-scoping-1-0"]["committed_parser_updates"] == parser_feedback
        assert previous["k4-scoping-2-0"]["assertions_supplied"] == 6
        [mixed] = wire["messages"][-3]["tool_calls"]
        assert json.loads(mixed["function"]["arguments"]) == {"assertions": actual_mixed}
        return [("handoff", scoping_handoff(("Parser reports do not prove forwarding.", "A local report does not observe forwarding.")))]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=8, max_reads=8, case_reserve=()), quotas=QUOTAS,
        question=f"Inspect available routing information on {CORE}.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 6 and replay.calls == [(CORE, RIB)]
    assert_committed_reads(result, store, replay)
    outcomes = runtime.events(result, "scoping_interaction_structure_item_outcome")
    assert [(row["tool_call_id"], row["item_index"]) for row in outcomes] == [
        ("k4-scoping-5-0", 0), ("k4-scoping-5-0", 1), ("k4-scoping-5-0", 2),
    ]
    assert privately_supplied_key not in json.dumps(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        edge = tx.topology(result.case_id).edges[update_ref]
        assert edge.relation_type == "ROUTE_NEXT_HOP"
        assert not runtime.events(result, "scoping_structural_assertion_committed")


@pytest.mark.parametrize(
    ("payload", "record_status"),
    (
        ('{"assertions":[malformed-private-value]', "UNSAFE_ARGUMENT_ENCODING"),
        ('{"assertions":["' + "x" * 66_000 + '"]}', "RECORD_LIMIT"),
    ),
    ids=("malformed", "over-bytes"),
)
async def test_c0_unsafe_assistant_stop_still_precedes_validation(tmp_path, monkeypatch, payload, record_status):
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes={(CORE, RIB): CORE_RIB.body()})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (RIB,)}))

    def reply(role, turn, wire):
        assert role == "scoping" and turn == 1
        return [("structure_update", {"assertions": []}), observe(CORE, RIB)]

    class RawScript(ScriptedProvider):
        def __call__(self, request):
            response = super().__call__(request)
            if self.attempts[-1][0] == "scoping" and self.turns["scoping"] == 1:
                calls = response.json()["choices"][0]["message"]["tool_calls"]
                calls[0]["function"]["arguments"] = payload
                return runtime.completion(calls=calls)
            return response

    provider = RawScript(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=4, max_reads=8, case_reserve=()), quotas=QUOTAS,
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 1 and replay.calls == []
    [archive] = runtime.events(result, "scoping_interaction_assistant_received")
    assert archive["record"] == {"status": record_status}
    [stopped] = runtime.events(result, "scoping_interaction_stopped")
    assert stopped["code"] == "SCOPING_INTERACTION_RECORD_FAILED"
    assert not runtime.events(result, "scoping_interaction_structure_item_outcome")
    assert "malformed-private-value" not in json.dumps(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)


async def test_run01_parser_vrrp_metadata_has_a_queryable_current_relation(tmp_path, monkeypatch):
    from test_k5_a_r_handoff import VRRP, exact_run01_captures

    row = (CORE, VRRP)
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes={row: exact_run01_captures()[row]})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (VRRP,)}))
    edge_ref = None

    def reply(role, turn, wire):
        nonlocal edge_ref
        assert role == "scoping"
        if turn == 1:
            return [observe(*row)]
        [result] = sdk_feedback(wire["messages"]).values()
        if turn == 2:
            metadata = result["committed_parser_updates"]
            instance = next(item for item in metadata["nodes"]["examples"] if item["category"] == "VRRP_INSTANCE")
            assert "state" in instance["fields"] and "virtual_ip" in instance["fields"]
            [first, *_] = metadata["edges"]["examples"]
            assert first["category"] == "VRRP_INSTANCE_ON_INTERFACE"
            edge_ref = first["id"]
            selector = metadata["edges"]["query"]
            assert selector == {"tool": "explore", "mode": "GET_RELATION_DETAIL", "ref_field": "relation_ref"}
            assert "cli-topology-v1:" not in json.dumps(metadata)
            return [(selector["tool"], {"mode": selector["mode"], selector["ref_field"]: edge_ref})]
        assert turn == 3
        query = result["evidence_access_feedback"]
        [edge] = query["edges"]
        assert query["status"] == "OK" and edge["id"] == edge_ref
        assert edge["relation_type"] == "VRRP_INSTANCE_ON_INTERFACE"
        return [("handoff", scoping_handoff(("No forwarding proof.", "The reported route only identifies a candidate.")))]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=4, max_reads=8, case_reserve=()), quotas=QUOTAS,
        question=f"Inspect VRRP instances on {CORE}.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 3 and replay.calls == [row]
    assert_committed_reads(result, store, replay)


@pytest.mark.parametrize("run", ["20261209-005213-Q1", "20261212-180304-Q1", "20261212-182059-Q1"])
async def test_q1_sourced_discoveries_reuse_parser_without_duplicate_writes(tmp_path, monkeypatch, run):
    """Only replay shared HTTP bodies. No prior delivery, graph or model answer is imported."""
    from hashlib import sha256
    from test_structural_assertions_k4 import ROOT
    from anthill.network.vrp_topology import PLATFORM

    archive = ROOT / ".anthill/ctbench" / run / "state.sqlite3.raw_outputs"
    vrrp, ip, brief = "display vrrp verbose", "display ip interface brief", "display interface brief"
    commands = {
        vrrp: "42d5b77c218187e1e22bc673c6feaadd8751be2ac67c6fc4482f2dd2cbd3f430",
        ip: "b960349d8fddace8e8be38db03398f0ef751e4316083349401c84b8207776151",
        brief: "7a0db3fef19d907e14e3c73b832840496bb3a6e5fe861a22155adf21a8aaa603",
    }
    if not archive.is_dir():
        pytest.skip("Q1 archive unavailable")
    envelopes = {}
    for command, digest in commands.items():
        [path] = archive.glob(f"*/sha256/{digest[:2]}/{digest}")
        data = path.read_bytes()
        assert sha256(data).hexdigest() == digest
        envelopes[CORE, command] = data
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes=envelopes)
    env = CTBenchEnvironment(replay, 1, {CORE: tuple(commands)}, replay_platforms={CORE: PLATFORM})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    received = {}

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, received)
        if turn == 1:
            return [observe(CORE, command) for command in commands]
        if turn == 2:
            def finding(subject, command, **properties):
                return {"subject": f"{CORE} {subject}", "attributes": properties,
                        "basis_refs": [receipt(received, CORE, command)]}

            return [("structure_update", {"assertions": [
                finding("Vlanif120 VRRP group 6", vrrp, state="Master", PriorityConfig=120, PriorityRun=120),
                finding("interface Vlanif120", ip, reported_ip_prefix="10.1.120.253/24",
                        physical_state="up", protocol_state="up"),
                finding("interface GE1/0/5", brief, Protocol="up(sd)",
                        protocol_marker="STP instance discarding"),
                finding("interface GE1/0/5", ip, protocol_state="up(sd)"),
            ]})]
        [result] = sdk_feedback(wire["messages"]).values()
        assert [row["outcome"] for row in result["results"]] == [
            "ALREADY_EXISTS", "ALREADY_EXISTS", "ALREADY_EXISTS", "INSUFFICIENT_BASIS",
        ], result
        return [("handoff", scoping_handoff(("Forwarding path", "Delivery remains unknown.")))]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=5, max_reads=4, case_reserve=()), quotas=QUOTAS,
        question=f"Inspect VRRP on {CORE}.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 3
    assert_committed_reads(result, store, replay)
    assert not runtime.events(result, "scoping_structural_assertion_committed")


@pytest.mark.parametrize(("run", "turn"), [
    ("20261209-005213-Q1", 9), ("20261212-180304-Q1", 24), ("20261212-182059-Q1", 24),
])
def test_q1_handoff_wire_material_roundtrip(run, turn):
    """Only reproject archived inputs. Actual role authorization is tested on fresh Cases."""
    import re
    from pydantic_core import to_json
    from anthill.evidence.material_names import CaseReferences, restore_material_ids
    from anthill.host.native_tools import project_material_arguments
    from test_structural_assertions_k4 import ROOT

    sdk = ROOT / ".anthill/ctbench" / run / "sdk"
    if not sdk.is_dir():
        pytest.skip("Q1 SDK archive unavailable")
    refs = CaseReferences(run, None)
    for i in range(1, turn + 1):
        request = json.loads((sdk / f"{i:04d}-request.json").read_bytes())["body"]
        original = request["messages"]
        projected, resolve = project_material_arguments(refs, original)
        for row, sent in zip(original, projected, strict=True):
            if row != sent:
                assert row["role"] in {"tool", "user"}
                assert restore_material_ids(json.loads(sent["content"]), refs.index) == json.loads(row["content"])

    def contents(batch):
        return to_json([json.loads(row["content"]) for row in batch if row["role"] in {"user", "tool"}])

    short = contents(projected)
    assert len(short) < len(contents(original))
    assert not re.search(rb"(?:span|receipt|obs):[0-9a-f-]{24,}", short)
    if run == "20261212-182059-Q1":
        [call] = json.loads((sdk / f"{turn:04d}-response.json").read_bytes())["body"]["choices"][0]["message"]["tool_calls"]
        cited = set(re.findall(r"span:[0-9a-f]{64}", call["function"]["arguments"]))
        # The mistyped reference was never shown. Only nine of ten have a name.
        assert len(cited) == 10
        [unknown] = cited.difference(refs.index.values())
        assert resolve({"source_refs": [unknown]})["source_refs"] == [unknown]
