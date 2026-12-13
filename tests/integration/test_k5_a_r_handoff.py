"""Initial handoff selection and actual Run 01 evidence on Mock SDK."""

import json
import sqlite3
from hashlib import sha256
from types import SimpleNamespace

import httpx
import openai
from native_tool_fixture import stored_material
import pytest
from native_tool_fixture import scoping_handoff
from test_structural_assertions_k4 import (
    CORE,
    OFFLINE_ORIGIN,
    Q37,
    QUOTAS,
    ROOT,
    FrozenCapture,
    ReplayOnly,
    ScriptedProvider,
    assert_committed_reads,
    collect_windows,
    locus,
    native_aggregate,
    observe,
    open_edges,
    open_relation,
    receipt,
    workbench,
)

from anthill.workbench.projection import material_ranges
from anthill.case.orchestration import context_projector
from anthill.case.orchestration.dynamic_scoping import RESULT_RELATION_LIMIT
from anthill.case.orchestration.scoping_runner import _initial_handoff_refs
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.claims import ObjectRef
from anthill.contracts.relations import OpenTopologyRelation, TopologySource
from anthill.contracts.scoping import ScopingGoal
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.context import TopologyPool

CLIENT = "EMPLOYEE_WIFI_CLIENT02"
SERVER = "GOOGLEWEBSERVER01"
VRRP = "display vrrp verbose"
NEIGHBOR = "ip neigh show dev eth0"
GATEWAY = "default_gateway_is"
ARCHIVE = ROOT / ".anthill/ctbench/k5-a-live-20261209/run-01"
READS = (
    (CLIENT, "ip addr"),
    (CLIENT, "ip route"),
    (SERVER, "ip addr"),
    (SERVER, "ip route"),
    (CLIENT, NEIGHBOR),
    ("AGG_SW_01", VRRP),
    ("AGG_SW_02", VRRP),
    (CORE, VRRP),
)


def test_initial_bundles_include_two_hop_relation_and_never_split():
    graph = TopologyPool(case_id="case:handoff-bundles")
    source = TopologySource(origin="LAB_DECLARED", refs=("test-inventory",))

    def add(obj):
        return graph.put_node(obj, source)

    seed = ObjectRef(object_type="DEVICE", identity={"device": "SEED"})
    refs = [add(seed).id] + [
        add(ObjectRef(object_type="DEVICE", identity={"device": f"D{i:02d}"})).id for i in range(12)
    ]

    def edge(i, j):
        return graph.put_edge(
            "OPEN",
            refs[i],
            refs[j],
            source,
            open_semantics=OpenTopologyRelation(label="disclosed_dependency"),
        ).id

    chain = [edge(i, i + 1) for i in range(8)]
    disconnected = edge(10, 11)
    goal = ScopingGoal(
        mode="INITIAL_SCOPE",
        objective="Read from the seed",
        known_objects=(seed,),
        structural_unknowns=("Where does the dependency lead?",),
        expected_result="report any related chain",
        boundary_devices=("SEED",),
    )
    all_refs = graph.nodes.keys() | graph.edges.keys()

    def select(current):
        return _initial_handoff_refs(graph, all_refs, current, goal, ("SEED",), chain, ())

    result = select(all_refs)
    assert len(result) == RESULT_RELATION_LIMIT
    assert chain[1] in result and chain[6] in result  # indirect relations are eligible
    assert chain[7] not in result and disconnected not in result
    assert all(
        {graph.edges[r].source, graph.edges[r].target} <= set(result)
        for r in result
        if r in graph.edges
    )
    for missing in (chain[0], refs[1]):
        blocked = select(all_refs - {missing})
        assert chain[0] not in blocked and missing not in blocked
    assert select(set(reversed(sorted(all_refs)))) == result


RETEST_ARCHIVE = ROOT / ".anthill/ctbench/k5-a-retest-live-20261209/run-01"
RETEST_READS = (
    (CLIENT, "ip addr"), (CLIENT, "ip route"), (SERVER, "ip addr"), (SERVER, "ip route"),
    (CLIENT, NEIGHBOR), (SERVER, NEIGHBOR), (CORE, VRRP), (CORE, "display ip routing-table"),
)


def exact_run01_captures(archive=ARCHIVE, reads=READS):
    if not (archive / "state.sqlite3").is_file():
        pytest.skip("K5-A Run 01 original read-only archive not installed")
    with sqlite3.connect(
        (archive / "state.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True
    ) as db:
        records = [json.loads(blob) for (blob,) in db.execute("select payload from observations")]
    digests = {row["case_id"] for row in records}
    case_digest = sha256(digests.pop().encode()).hexdigest()
    assert not digests
    sources = {}
    for row in records:
        [stream] = [o for o in row["raw_output_refs"] if o["stream"] == "stdout"]
        command = row["request"]["args"]["command"]
        sources[row["device"], command] = FrozenCapture(
            archive,
            case_digest,
            row["payload"]["http_body_sha256"],
            stream["digest"],
            stream["captured_bytes"],
        )
    assert set(sources) == set(reads)
    return {key: sources[key].body() for key in reads}


@pytest.mark.parametrize("generation,receiver", [
    *(("original", receiver) for receiver in ("authorized", "revoked", "expired")),
    *(("k5b", receiver) for receiver in ("authorized", "revoked", "expired", "endpoint_denied")),
])
async def test_run01_gateway_bundle_mock_wire(tmp_path, monkeypatch, generation, receiver):
    """Real frozen output bytes, new legitimate receipt refs, no live provider or device."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    reads = RETEST_READS if generation == "k5b" else READS
    archive = RETEST_ARCHIVE if generation == "k5b" else ARCHIVE
    replay = ReplayOnly(
        question=37,
        devices=tuple(p.name for p in Q37.iterdir() if p.is_dir()),
        envelopes=exact_run01_captures(archive, reads),
    )
    environment = CTBenchEnvironment.from_captures(replay, 37, Q37)
    case = CTBenchCase.load(Q37.parent / "q37_full_question_information.json")
    store = SQLiteDomainStore(tmp_path / "remediation-run01.sqlite3")
    windows = {}
    refs = []
    result_refs = []
    gateway_refs = []
    gda_wire = []

    if receiver != "authorized":
        original = context_projector.select_topology

        def select_for_receiver(**kwargs):
            # After the Scoping snapshot, drive the real current projection with
            # a receiver who cannot cite the captured CORE material. The fixture
            # does not mutate the graph, formal handoff, or raw bytes.
            if revoke_after_handoff:
                if receiver == "revoked":
                    permits = kwargs["permits"]
                    kwargs["permits"] = lambda row: row.device != CORE and permits(row)
                elif receiver == "endpoint_denied":
                    kwargs["devices"] = kwargs["devices"] - {CORE}
                else:
                    kwargs["epochs"] = kwargs["epochs"].model_copy(
                        update={"state_epoch": "test-receiver-advanced"}
                    )
            return original(**kwargs)

        monkeypatch.setattr(context_projector, "select_topology", select_for_receiver)
    revoke_after_handoff = False

    def case_id():
        with sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True) as db:
            [(ref,)] = db.execute("select case_id from cases")
            return ref

    def response(role, turn, wire):
        if role == "gda":
            pack = workbench(wire)["context_pack"]
            gda_wire.append(pack)
            if turn == 1:
                assert bool(open_edges(pack["topology"], GATEWAY)) == (receiver == "authorized")
                handoff = pack["scoping_result"].get("topology_refs", [])
                if receiver == "authorized":
                    assert handoff == result_refs
                else:
                    assert set(handoff) < set(result_refs)
                    # Other parser edges can have independent, still-authorized sources.
                    assert len(gateway_refs) == 1 and gateway_refs[0] in result_refs
                    assert gateway_refs[0] not in handoff
                assert not set(refs) & {
                    r.get("source_ref") for r in material_ranges(workbench(wire))
                }
                return [("explore", {"mode": "GET_RELATIONS", "relation_type": "open:" + GATEWAY})]
            assert turn == 2
            assert bool(open_edges(pack["evidence_access_feedback"], GATEWAY)) == (
                receiver == "authorized"
            )
            return [
                (
                    "respond",
                    {
                        "decision": "abstain",
                        "summary": "Local gateway only; forwarding unverified.",
                    },
                )
            ]
        assert role == "scoping"
        collect_windows(wire, windows)
        if turn in (1, 2):
            return [observe(*key) for key in reads[(turn - 1) * 4 : turn * 4]]
        if turn == 3:
            wanted = ((CLIENT, "ip route"), (CLIENT, NEIGHBOR), (CORE, VRRP))
            assert "default via 10.1.110.254 dev eth0" in windows[(*wanted[0], 0)]["text"]
            assert "00:00:5e:00:01:05" in windows[(*wanted[1], 0)]["text"]
            assert "Vlanif110 | Virtual Router 5" in windows[(*wanted[2], 0)]["text"]
            refs.extend(receipt(windows, *key) for key in wanted)
            return [
                (
                    "structure_update",
                    {
                        "assertions": [
                            open_relation(
                                locus(CLIENT, "interface", "eth0"),
                                "default_gateway_via" if generation == "k5b" else GATEWAY,
                                (locus(CORE, "vrrp_instance", "Vlanif110/VRID5") if generation == "k5b"
                                 else locus(CORE, "interface", "Vlanif110")),
                                refs,
                                "Client gateway VIP and CORE VRRP Master vMAC match.",
                            )
                            | {"attributes": {"via_vip": "10.1.110.254", "vrid": 5}}
                        ]
                    },
                )
            ]
        assert turn == 4
        _, aggregate = native_aggregate(wire, expected_id="k4-scoping-3-0")
        [item] = aggregate["results"]
        assert item["outcome"] == "WRITTEN"
        [edge_ref] = item["refs"]
        gateway_refs.append(edge_ref)
        assert open_edges(workbench(wire)["context_pack"]["topology"], GATEWAY)
        with store.transaction(write=False) as tx:
            actual = tx.topology(case_id())
        assert len(actual.nodes) >= RESULT_RELATION_LIMIT
        assert edge_ref in actual.edges
        form = sorted(actual.nodes.keys() | actual.edges.keys(), key=actual.semantic_key)
        if generation == "original":
            assert form.index(edge_ref) >= RESULT_RELATION_LIMIT  # old ordering still loses it
        # Capture actual formal ScopingResult inside first GDA via independent store read.
        return [
            ("handoff", scoping_handoff(("Remote gateway not observed.", "Forwarding remains unverified.")))
        ]

    def recording_response(role, turn, wire):
        if role == "gda" and turn == 1:
            with store.transaction(write=False) as tx:
                [saved] = tx.scoping_results(case_id())
            result_refs.extend(saved.topology_refs)
        return response(role, turn, wire)

    if receiver != "authorized":
        from anthill.case.orchestration.scoping_runner import ScopingRunner

        initialize = ScopingRunner.initialize_scoping

        async def initialized(s):
            nonlocal revoke_after_handoff
            handoff = await initialize(s)
            revoke_after_handoff = True
            return handoff

        monkeypatch.setattr(ScopingRunner, "initialize_scoping", initialized)

    provider = ScriptedProvider(recording_response)
    real_sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: real_sdk(
            **kw,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
        ),
    )
    result = await _diagnose(
        SimpleNamespace(model="fixture"),
        case,
        store,
        {
            "OPENAI_API_KEY": "offline-only-k5a-r-fixture",
            "OPENAI_BASE_URL": OFFLINE_ORIGIN,
            "ANTHILL_DEEPSEEK_THINKING": "false",
        },
        environment,
        "case:ctbench-q37:k5-a-r-handoff-",
        quotas=QUOTAS,
    )
    provider.require_transport_evidence(result)
    assert provider.turns == {"scoping": 4, "gda": 2}
    assert result.diagnostic_decision == "abstain", result.termination
    assert replay.calls == list(reads)
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
    [edge] = [e for e in graph.edges.values() if e.relation_label == f"open:{GATEWAY}"]
    assert {edge.id, edge.source, edge.target} <= set(result_refs)
    if generation == "k5b":
        index = stored_material(store, result.case_id)
        refs = [index[ref] for ref in refs]
        assert set(edge.sources[0].refs) == set(refs)
        assert edge.attributes["open:via_vip"] == "10.1.110.254"
        assert set(edge.attribute_sources["open:vrid"][0].refs) == {refs[2]}
        assert graph.nodes[edge.target].object.object_type == "VRRP_INSTANCE"
        assert graph.nodes[edge.target].attributes["virtual_ip"] == "10.1.110.254"
        assert edge.relation_type == "OPEN"
        assert edge.sources[0].validation.rule == "cli_default_gateway_is:v1"
        assert len(edge.sources[0].validation.locators) == 3
    assert len(result_refs) <= RESULT_RELATION_LIMIT
    print(
        json.dumps(
            {
                "http_bodies": [digest for _, digest, _ in provider.attempts],
                "graph_refs": [edge.id, edge.source, edge.target],
                "actual_handoff_count": len(result_refs),
                "replayed_read_count": len(replay.calls),
                "receiver": receiver,
                "generation": generation,
                "gda_queried_relation": bool(gda_wire),
            }
        )
    )
