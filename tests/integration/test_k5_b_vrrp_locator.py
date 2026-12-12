"""K5-B/T3: resolve network locators through production Initial Scoping, not guessed IDs."""
import json
import sqlite3
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import httpx
import openai
import pytest
from native_tool_fixture import scoping_handoff
from test_structural_assertions_k4 import (
    CORE, OFFLINE_ORIGIN, Q37, QUOTAS, ROOT, FrozenCapture, ReplayOnly,
    ScriptedProvider, assert_committed_reads, collect_windows, locus, native_aggregate,
    observe, receipt,
)

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network import derivation
from anthill.network.context import TopologyPool

ARCHIVE = ROOT / ".anthill/ctbench/k5-a-retest-live-20261209/run-03"
CLI = "display vrrp verbose"
INTERFACE = "Vlanif110"
CLIENT = "EMPLOYEE_WIFI_CLIENT02"
SERVER = "GOOGLEWEBSERVER01"
READS = ((CLIENT, "ip addr"), (CLIENT, "ip route"), (SERVER, "ip addr"), (SERVER, "ip route"), (CORE, CLI))
VRID = "5"
VIP = "10.1.110.254"


def _run03():
    state = ARCHIVE / "state.sqlite3"
    if not state.is_file():
        pytest.skip("K5-A-Retest Run 03 original read-only archive not installed")
    with sqlite3.connect(state.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        rows = [json.loads(payload) for payload, in db.execute("select payload from observations")]
    captures = {}
    for item in rows:
        device, command = item["device"], item["request"]["args"]["command"]
        if (device, command) not in READS:
            continue
        [stdout] = [ref for ref in item["raw_output_refs"] if ref["stream"] == "stdout"]
        captures[device, command] = FrozenCapture(
            ARCHIVE, sha256(item["case_id"].encode()).hexdigest(), item["payload"]["http_body_sha256"],
            stdout["digest"], stdout["captured_bytes"],
        ).body()
    original_locators = []
    for turn in (4, 5):
        wire = json.loads((ARCHIVE / "sdk" / f"{turn:04d}-response.json").read_bytes())
        # The immutable SDK response envelope itself records the exact model locator.
        calls = wire["body"]["choices"][0]["message"]["tool_calls"]
        [actual] = [c for c in calls if c["function"]["name"] == "structure_update"]
        original_locators.append(json.loads(actual["function"]["arguments"])["assertions"][0]["target"])
    compound_vip, compound = original_locators
    assert compound_vip == locus(CORE, "vrrp_instance", f"{INTERFACE}/VRID{VRID}") | {
        "context": {"virtual_ip": VIP},
    }
    assert compound == locus(CORE, "vrrp_instance", f"{INTERFACE}/VRID{VRID}")
    return captures, compound_vip, compound


def _assertion(subject, source):
    return {"kind": "object", "subject": subject, "basis_refs": [source]}


def _node_id(case, family):
    return TopologyPool(case_id=case).node_id(ObjectRef(
        object_type=ObjectType.VRRP_INSTANCE,
        identity={"device": CORE, "interface": INTERFACE, "vrid": VRID, "family": family},
    ))


@pytest.mark.parametrize("scenario", (
    "original-run03", "two-cited-families-control", "conflicting-selectors", "complete-fallback-control",
))
async def test_initial_vrrp_locator_uses_authorized_candidates_and_preserves_existing_id(
    tmp_path, monkeypatch, scenario,
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    envelopes, original_vip, original_compound = _run03()
    dual_family = scenario == "two-cited-families-control"
    defer_instance = scenario == "complete-fallback-control"
    if defer_instance:
        normal = derivation._derive_vrp_topology

        def defer_graph_projection(observation):
            derived = normal(observation)
            if derived is None or observation.device != CORE:
                return derived

            def target_of_test(obj):
                return (isinstance(obj, ObjectRef) and obj.object_type is ObjectType.VRRP_INSTANCE
                        and obj.identity.get("interface") == INTERFACE)

            # Leave capture, receipts and the underlying real validator intact.
            # Suppress only automatic graph publication for the one instance.
            return replace(
                derived,
                relations=tuple(edge for edge in derived.relations if not target_of_test(edge.source_object)),
                attributes=tuple(row for row in derived.attributes if not target_of_test(row[0])),
            )

        monkeypatch.setattr(derivation, "_derive_vrp_topology", defer_graph_projection)
    if dual_family:
        # Only the ambiguity control adds a second block. The positive real-run
        # arm uses untouched archived HTTP and verifies its full byte identity.
        control = json.loads(envelopes[CORE, CLI])
        control["result"] += "\n" + "\n".join((
            f"{INTERFACE} | Virtual Router {VRID}", "State          : Backup",
            "Virtual IP     : 2001:db8:110::fe", "Virtual MAC    : 0000-5e00-0205",
        )) + "\n"
        envelopes[CORE, CLI] = json.dumps(control).encode()
    replay = ReplayOnly(question=37, devices=tuple(p.name for p in Q37.iterdir() if p.is_dir()),
                        envelopes=envelopes)
    store = SQLiteDomainStore(tmp_path / "k5-b-s1.sqlite3")
    case = f"case:ctbench-q37:k5b-s1-{scenario}-"
    collected = {}
    partial = locus(CORE, "vrrp_instance", INTERFACE) | {"context": {"vrid": VRID}}
    explicit = partial | {"context": {"vrid": VRID, "family": "IPv4"}}
    unresolved = ("AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_UNRESOLVED")
    missing_basis = ("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE")
    success = ("ALREADY_EXISTS", None)
    ambiguity = ("AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_AMBIGUOUS")
    baseline = None

    def current_case():
        with sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True) as db:
            [(actual,)] = db.execute("select case_id from cases")
        return actual

    def candidates():
        with store.transaction(write=False) as tx:
            graph = tx.topology(current_case())
        return {ref: node for ref, node in graph.nodes.items()
                if node.object.object_type is ObjectType.VRRP_INSTANCE
                and node.object.identity["interface"] == INTERFACE}

    def reply(role, turn, wire):
        nonlocal baseline
        assert role == "scoping"
        collect_windows(wire, collected)
        if turn <= 2:
            return [observe(*key) for key in READS[(turn - 1) * 4:turn * 4]]
        owner = receipt(collected, CORE, CLI)
        actual_case = current_case()
        canonical = _node_id(actual_case, "ipv4")
        ids = {canonical, *([_node_id(actual_case, "ipv6")] if dual_family else [])}
        client = receipt(collected, CLIENT, "ip route")
        if turn == 3:
            baseline = candidates()
            if defer_instance:
                assert not baseline
                return [("structure_update", {"assertions": [
                    _assertion(partial, owner), _assertion(explicit, owner),
                ]})]
            assert baseline.keys() == ids
            return [("structure_update", {"assertions": [
                _assertion(partial, owner),
                _assertion(original_vip, owner),
                _assertion(original_compound, owner),
                _assertion(explicit, owner),
            ]})]

        _, batch = native_aggregate(wire, expected_id=f"k4-scoping-{turn-1}-0")
        result = batch["results"]
        codes = [(item["outcome"], item.get("code")) for item in result]
        if defer_instance:
            if turn == 4:
                assert codes == [unresolved, ("WRITTEN", None)]
                assert result[1]["refs"] == [canonical] and result[1]["basis_indices"] == [0]
                baseline = candidates()
                assert baseline.keys() == ids
                [source] = baseline[canonical].sources
                assert source.validation is not None and source.validation.locators
                return [("structure_update", {"assertions": [
                    _assertion(partial, owner), _assertion(original_vip, owner),
                ]})]
            assert turn == 5 and codes == [success, success] and candidates() == baseline
            assert all(item["refs"] == [canonical] and item["basis_indices"] == [0] for item in result)
            return [("handoff", scoping_handoff(("The owner was bounded.", "Forwarding remains unverified.")))]
        assert candidates() == baseline  # No new identity, mutation or duplicate provenance.
        if turn == 4:
            expected = ambiguity if dual_family else success
            assert codes == [expected, success, expected, success]
            for item in result:
                if item["outcome"] == "ALREADY_EXISTS":
                    assert item["refs"] == [canonical] and item["basis_indices"] == [0]
                else:
                    assert "IP family" in item["detail"] and "refs" not in item
                    assert not any(ref in item["detail"] for ref in ids)
            if scenario == "original-run03":
                controls = [
                    _assertion(partial | {"context": {"vrid": "255"}}, owner),
                    _assertion(partial | {"name": "Vlanif999"}, owner),
                    _assertion(original_compound | {"context": {"vrid": "6"}}, owner),
                    _assertion(explicit | {"device": "UNKNOWN"}, owner),
                ]
            elif dual_family:
                controls = [
                    _assertion(partial, client),
                    _assertion(explicit | {"device": CLIENT}, client),
                    _assertion(_node_id("case:another-case", "ipv4"), owner),
                    _assertion(explicit | {"context": {"vrid": VRID, "family": "ipv4",
                                                      "virtual_ip": "2001:db8:110::fe"}}, owner),
                ]
            else:
                controls = [
                    _assertion(explicit | {"context": {"vrid": VRID, "family": "ipv4", "vrf": "private"}}, owner),
                    _assertion(original_compound | {"context": {"interface": "Vlanif120"}}, owner),
                    _assertion(original_compound | {"context": {"virtual_ip": "10.1.110.253"}}, owner),
                    _assertion(explicit, "receipt:missing-k5b-domain-proof"),
                ]
            return [("structure_update", {"assertions": controls})]
        assert turn == 5
        assert codes == [unresolved] * 3 + [missing_basis if scenario == "conflicting-selectors" else unresolved]
        assert all("refs" not in item for item in result)
        return [("handoff", scoping_handoff(("Owner evidence stays bounded.", "Forwarding remains unverified.")))]

    provider = ScriptedProvider(reply)
    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    result = await _diagnose(
        SimpleNamespace(model="fixture"), CTBenchCase.load(Q37.parent / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "offline-k5b-s1", "OPENAI_BASE_URL": OFFLINE_ORIGIN,
                "ANTHILL_DEEPSEEK_THINKING": "false"},
        CTBenchEnvironment.from_captures(replay, 37, Q37), case, quotas=QUOTAS, scoping_only=True,
    )
    provider.require_transport_evidence(result)
    assert provider.turns == {"scoping": 5}
    assert replay.calls == list(READS)
    assert_committed_reads(result, store, replay)
    assert candidates() == baseline

