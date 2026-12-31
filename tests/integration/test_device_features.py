"""Exercise the serialized offline tool, delivery and HANDOFF path."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnostic_ledger import actions, checked_progress, handoff, item, rows, update
from test_q1_context_retention import bodies
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.case.ledger import LedgerEntry, initialize_ledger
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.host import history, loop
from anthill.host.budget import BudgetResource as Budget
from anthill.host.history import confirm_delivery, source_revision
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.topology import feature_enrichment
from anthill.topology.feature_enrichment import merge_features
from anthill.topology.proposals import RecordTopology
from anthill.topology.query import source_lookup
from anthill.topology.tools import update_topology
from tests.archive_fixture import archive_case

COMMAND = "display current-configuration"
INITIAL = "ospf 1\nacl number 2000\n"
FIRST = INITIAL + "#" * (MAX_WINDOW_BYTES - len(INITIAL) - 1) + "\n"
LATER = "ospf 1\nnat outbound 2000\ntraffic-policy WAN outbound\n"
CONFIG = FIRST + LATER + "return\n"


def window(first, last):
    return "read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [first, last]}


def members(topology):
    return [m for c in topology["components"] for m in c["members"]]


def edge_ids(topology):
    return [n["edge"] for m in members(topology) for group in m["neighbors"].values()
            for n in group if n["at"] != "target"]


def features(properties):
    return [v for group in properties.get("observed_features", []) for v in group["values"]]


def nodes(*names, relations=None):
    return record_nodes(["task:question"], *(dict(id=n, type="device") for n in names),
                        basis="unresolved", note="Check connectivity.", relations=relations or [])


async def test_feature_handoff_and_verification(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "features.db")
    turns = Counter()
    notices = []
    reports = []
    wires = []
    scanned = []
    detect = feature_enrichment.detect_features

    def trace(text):
        scanned.append(text)
        return detect(text)

    monkeypatch.setattr(feature_enrichment, "detect_features", trace)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        view = ctx["projection"]
        if role == SCOPING:
            if n == 1:
                return [read(COMMAND, "B")]
            if n == 2:
                return [window(1, 2)]
            if n == 3:
                return [query()]
            if n == 4:
                with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
                    assert tx.pending_features(CASE, "B") == {
                        "OSPF": ["O1", None], "ACL": ["O1", None],
                    }
                    assert not tx.topology(CASE).nodes
                return [nodes("B", "C")]
            if n == 5:
                return [nodes(relations=[dict(source="B", relation="link", target="C")])]
            if n == 6:
                return [query()]
            return [handoff("B", "C")]
        if role == GDA:
            if n == 1:
                b = next(r for r in members(view["topology"]) if r["id"] == "B")
                assert features(b["properties"]) == ["ACL", "OSPF"]
                assert rows(store) == [
                    item(d, f, refs=[], note="") for d, f in
                    [("B", None), ("B", "ACL"), ("B", "OSPF"), ("C", None)]
                ]
                assert view["diagnostic_ledger"] == [
                    {"device": "B", "status": "PENDING", "features": [
                        {"feature": f, "status": "PENDING"} for f in ("ACL", "OSPF")
                    ]},
                    {"device": "C", "status": "PENDING"},
                ]
                return [update(item(feature="OSPF"), item(feature="ACL"),
                               item(feature="NAT", note="Check if translation is required.")),
                        ("update_hypothesis", {"hypotheses": [
                            {"mechanism": "An ACL on B may block the destination."}]})]
            if n == 2:
                return [("request", {"receiver": "HVA", "hypothesis": "H1@1"}), WAIT]
            for event in ctx["events"]:
                if event.get("system", {}).get("kind") == "feature_discovered":
                    notices.append(event["system"])
                if event.get("message", {}).get("primitive") == "REPORT":
                    reports.append(event["message"])
            if any(e.get("system", {}).get("kind") == "feature_discovered" for e in ctx["events"]):
                return [update(item(feature="NAT", note="Verify outbound policy."),
                               item(feature="QOS"), item(feature="Custom dependency"))]
            return [WAIT]
        assert role == HVA
        if n in (2, 3):
            assert any(b["text"] == LATER for b in bodies(wires[-1]))
        if n <= 2:
            return [window(4, 6)]
        return [inconclusive("Q1", "ACL contents are still unknown."), WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"B": {COMMAND: CONFIG}, "C": {COMMAND: "return"}},
        root=SCOPING, question="B cannot reach C.", allow_model_raw_output=True, submitted=wires,
    )
    assert reads == [("B", COMMAND)]
    assert notices == [dict(kind="feature_discovered", device="B", observation_id="O1",
                            added_features=["NAT", "QOS"])]
    assert [m["request_id"] for m in reports] == ["Q1"]
    assert [a["result"]["text"] for a in actions(store, "read_observation")] == [
        INITIAL, LATER, LATER,
    ]
    assert scanned == [FIRST, INITIAL, LATER, LATER]
    assert [r["feature"] for r in rows(store) if r["feature"]] == [
        "ACL", "Custom dependency", "NAT", "OSPF", "QOS"]
    nat = next(r for r in rows(store) if r["feature"] == "NAT")
    assert nat["note"] == "Verify outbound policy."
    with store.transaction(write=False) as tx:
        assert not tx.pending_features(CASE, "B")
        assert not tx.spans(CASE)
        assert len(tx.topology(CASE).edges) == 1


def test_serialized_creation_and_duplicate_discovery(tmp_path):
    store = SQLiteDomainStore(tmp_path / "concurrent.db")
    _, _, _, root, _ = archive_case(store, CASE)
    archive_case(store, "other")
    with store.transaction() as tx:
        tx.add_task(CASE, "T1", ())
        other = tx.add_instance(CASE, GDA, fingerprint="fixture", task_id="T1")
        done = tx.add_instance(CASE, GDA, fingerprint="fixture", task_id="T0")
        tx.change_status(CASE, done, "RUNNING", "DONE")

    barrier = Barrier(4)

    def commit(name):
        barrier.wait()
        with store.transaction() as tx:
            if name == "create":
                create(tx, root)
            else:
                merge_features(tx, tx.topology(CASE), "CE", {name: "O1"}, task_id="T0")

    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(commit, ("create", "OSPF", "NAT", "NAT")))
    with store.transaction(write=False) as tx:
        node = tx.topology(CASE).nodes["CE"]
        assert sorted(r.value for r in node.properties["observed_features"]) == ["NAT", "OSPF"]
        assert not tx.pending_features(CASE, "CE")
        assert sorted(f for _, e in tx.pending(CASE, root) for f in e["added_features"]) == [
            "NAT", "OSPF"]
        assert not tx.pending(CASE, other) and not tx.pending(CASE, done)
        assert not tx.topology("other").nodes and not tx.pending_features("other", "CE")
        assert not tx.pending("other", root)


def create(tx, actor, **extra):
    # Invoke the same application function with a diagnostic task owner as caller.
    turn = uuid4().hex
    tx.claim_turn(CASE, actor, turn)
    tx.record(CASE, kind="invoked", turn=turn, actor=actor, basis=source_revision(tx, CASE))
    action = RecordTopology.model_validate({**nodes("CE")[1], **extra})
    result = update_topology(tx, CASE, actor, action, epochs=None, allow_model_raw_output=True)
    tx.end_turn(CASE, turn)
    return result


def test_failed_creation_and_merge_then_retry(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "failure.db")
    _, _, _, actor, _ = archive_case(store, CASE)
    with store.transaction() as tx:
        merge_features(tx, tx.topology(CASE), "CE", {"OSPF": "O1"})
        assert create(tx, actor, basis="observed")["status"] == "FAILED"
        assert not tx.topology(CASE).nodes and not tx.pending(CASE, actor)

    original = DomainTransaction.replace_topology

    def fail_property(self, before, after):
        original(self, before, after)
        if after.nodes["CE"].properties:
            raise RuntimeError("property fault after write")

    with monkeypatch.context() as patch, store.transaction() as tx:
        patch.setattr(DomainTransaction, "replace_topology", fail_property)
        assert create(tx, actor)["status"] == "UPDATED"
        assert not tx.topology(CASE).nodes["CE"].properties
        assert not tx.pending(CASE, actor)
    with store.transaction() as tx:
        assert create(tx, actor)["status"] == "UNCHANGED"
        assert tx.pending_features(CASE, "CE") == {"OSPF": ["O1", None]}
        assert not tx.pending(CASE, actor)
        def fail_notice(*args):
            raise RuntimeError("inbox fault")

        with monkeypatch.context() as patch:
            patch.setattr(DomainTransaction, "enqueue", fail_notice)
            merge_features(tx, tx.topology(CASE), "CE", {"ACL": "O2"})
            assert not tx.topology(CASE).nodes["CE"].properties
            assert not any(e["kind"] == "feature_discovered" for e in tx.diagnosis_events(CASE))
        merge_features(tx, tx.topology(CASE), "CE", {"ACL": "O2"})
        assert not tx.pending_features(CASE, "CE")
        assert [e["added_features"] for _, e in tx.pending(CASE, actor)] == [["ACL", "OSPF"]]


async def test_confirmed_prefix_only_and_failure_isolation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "prefix.db")
    record, call, context, actor, _ = archive_case(store, CASE)
    row = record(data=b"router bgp 123\nnat outbound 1\n", committed=False)
    row.payload["command_family"] = "running_config_daemon"
    with store.transaction() as tx:
        tx.append_observation(row)
        create(tx, actor)
    denied = await call(observation="O999")
    assert denied["outcome"] == "REJECTED"
    result = await call(lines=[1, 2])
    assert result["result"]["text"] == "router bgp 123\nnat outbound 1\n"
    origin = [result["turn"], 0, "window:O1:0:15"]
    prefix = dict(result["result"], text="router bgp 123\n", end_byte=15, material_ref=origin[2])
    view = {"events": [], "projection": {
        "material_refs": [origin[2]], "feedback": [{"result": prefix}],
        "source_revision": {"origins": [origin]},
    }}
    with store.transaction() as tx:
        assert not tx.pending(CASE, actor)
        assert confirm_delivery(tx, CASE, actor, "prefix", view, (), [origin[2]])
        assert [e["added_features"] for _, e in tx.pending(CASE, actor)] == [["BGP"]]

        graph = tx.topology(CASE)
        props = graph.nodes["CE"].properties
        props["unrelated"] = props["observed_features"]
        _, visible = source_lookup(tx, tx.get(CASE), None, True)
        assert set(visible(graph).nodes["CE"].properties) == {"observed_features"}
        _, restricted = source_lookup(tx, tx.get(CASE), None, False)
        assert not restricted(graph).nodes["CE"].properties

    def fail(text):
        raise RuntimeError("detector unavailable")

    monkeypatch.setattr(feature_enrichment, "detect_features", fail)
    again = await call(lines=[1, 2], presented=context())
    assert again["result"]["text"] == result["result"]["text"]
    with store.transaction(write=False) as tx:
        assert len(tx.pending(CASE, actor)) == 1


async def test_changed_pin_between_handoff_and_first_projection(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "first.db")
    turns = Counter()
    load = loop.load_context
    notices = []

    def concurrent_update(tx, case_id, actor, *args):
        if tx.instances(case_id)[actor]["capability"] == GDA and not turns[GDA]:
            merge_features(tx, tx.topology(case_id), "B", {"NAT": "O1"})
        return load(tx, case_id, actor, *args)

    monkeypatch.setattr(loop, "load_context", concurrent_update)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [read(COMMAND, "B")], 2: [window(1, 2)], 3: [nodes("B")],
                    4: [query()], 5: [handoff("B")]}[n]
        notices.extend(e["system"]["added_features"] for e in ctx["events"]
                       if e.get("system", {}).get("kind") == "feature_discovered")
        if n == 1:
            topology = ctx["projection"]["topology"]
            props = next(m["properties"] for m in members(topology) if m["id"] == "B")
            assert features(props) == ["ACL", "OSPF", "NAT"]
            return [window(4, 6)]
        if n == 2:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "A policy on B could drop the target traffic."}]})]
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"B": {COMMAND: CONFIG}},
                       root=SCOPING, question="B is unreachable.", allow_model_raw_output=True)
    assert notices == [["NAT"], ["QOS"]]
    assert actions(store, "update_hypothesis")[0]["feedback"]["status"] == "UPDATED"


def test_pending_keeps_reader_task_and_rejects_unauthorized_feature_edits(tmp_path):
    store = SQLiteDomainStore(tmp_path / "domains.db")
    _, _, _, actor, _ = archive_case(store, CASE)
    with store.transaction() as tx:
        tx.add_task(CASE, "T1", ())
        other = tx.add_instance(CASE, GDA, fingerprint="fixture", task_id="T1")
        merge_features(tx, tx.topology(CASE), "CE", {"ACL": "O1"}, task_id="T1")
        merge_features(tx, tx.topology(CASE), "CE", {"NAT": "O2"}, task_id="T0")
        result = create(tx, actor, nodes=[
            dict(id="bad", type="device", properties={"observed_features": ["DNS"]}),
            dict(id="CE", type="device"),
        ])
        assert result["status"] == "PARTIAL"
        assert result["errors"][0]["code"] == "READ_ONLY_PROPERTY"
        assert [e["added_features"] for _, e in tx.pending(CASE, actor)] == [["NAT"]]
        assert [e["added_features"] for _, e in tx.pending(CASE, other)] == [["ACL"]]


async def test_non_configuration_and_unconfirmed_window(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "ignored.db")
    record, call, context, actor, _ = archive_case(store, CASE)
    record(data=b"router bgp 1\n")
    calls = []
    monkeypatch.setattr(feature_enrichment, "detect_features", calls.append)
    assert (await call(lines=[1, 1]))["result"]["text"] == "router bgp 1\n"
    view = context()
    with store.transaction() as tx:
        assert confirm_delivery(tx, CASE, actor, "index", view, (), ())
        refs = view["projection"]["material_refs"]
        assert confirm_delivery(tx, CASE, actor, "view", view, (), refs)
        assert not tx.pending_features(CASE, "CE")
    assert not calls


@pytest.mark.parametrize("node_first", [False, True])
async def test_scoping_complete_cli_without_restore(tmp_path, monkeypatch, node_first):
    store = SQLiteDomainStore(tmp_path / "initial.db")
    steps = [nodes("B"), read(COMMAND, "B")]
    if not node_first:
        steps.reverse()
    steps.extend([query(), handoff("B")])
    initial = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [steps.pop(0)]
        if not initial:
            initial.extend(members(ctx["projection"]["topology"]))
        return [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, {"B": {COMMAND: INITIAL}},
                                     root=SCOPING, question="B is unreachable.")
    assert reads == [("B", COMMAND)]
    assert not actions(store, "read_observation")
    assert rows(store) == [item("B", f, refs=[], note="") for f in (None, "ACL", "OSPF")]
    assert actions(store, "read_cli")[0]["result"]["text"] == INITIAL
    assert features(initial[0]["properties"]) == ["ACL", "OSPF"]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        staged = [e["features"] for e in events if e["kind"] == "pending_features"]
        assert staged == ([] if node_first else [{"ACL": ["O1", None], "OSPF": ["O1", None]}, {}])
        assert not tx.pending_features(CASE, "B")
        assert not any(e["kind"] == "feature_discovered" for e in events)


async def test_feature_seed_preserves_progress_and_visibility(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "replay.db")
    graph = record_nodes(
        ["task:question"], dict(id="B", type="device"),
        dict(id="p1", type="interface", properties={"device": "B"}),
        basis="unresolved", note="Inspect the affected port.",
    )
    steps = [graph, read(COMMAND, "B"), query(), handoff("p1")]
    await first_handoff_topology(store, monkeypatch, {"B": INITIAL}, steps, "B is unreachable.")
    initial = [item("B", f, refs=[], note="") for f in (None, "ACL", "OSPF")]
    assert rows(store) == initial
    with store.transaction() as tx:
        pins = tx.tasks(CASE)["T0"]
        tx.add_task(CASE, "T1", pins)
        initialize_ledger(tx, CASE, "T1", pins, allow_text=False)
        assert checked_progress(tx.ledger_entries(CASE, "T1")) == initial[:1]
        closed = item("B", "OSPF", "INVESTIGATED", refs=["E1"], note="Route verified.")
        tx.upsert_ledger(CASE, "T0", [LedgerEntry(**closed)])
        initialize_ledger(tx, CASE, "T0", pins, allow_text=True)
    assert rows(store) == [*initial[:2], closed]


async def first_handoff_topology(store, monkeypatch, configs, steps, question):
    def respond(ctx):
        return [steps.pop(0)] if ctx["capability"] == SCOPING else [WAIT]

    captures = {d: {COMMAND: text} for d, text in configs.items()}
    _, wires, _ = await run_captures(store, monkeypatch, respond, captures,
                                     root=SCOPING, question=question)
    return next(ctx["projection"]["topology"] for ctx in wires if ctx["capability"] == GDA)


@pytest.mark.parametrize("include_devices", [False, True])
async def test_interface_handoff_device_scope(tmp_path, monkeypatch, include_devices):
    """Q66 interface endpoints and Q67 exclusion of an explored switch."""
    store = SQLiteDomainStore(tmp_path / "interfaces.db")
    ports = {"PE3:Ethernet1/0/0": "PE3", "SZ_AR:Ethernet1/0/1": "SZ_AR"}
    configs = {"PE3": "mpls\n", "SZ_AR": "bgp 65001\n", "AGG_SW_01": "stp enable\n"}
    graph = record_nodes(
        ["task:question"], *(dict(id=d, type="device") for d in configs),
        *(dict(id=p, type="interface", properties={"device": d}) for p, d in ports.items()),
        basis="unresolved", note="Check the link between the two routers.",
        relations=[dict(source="SZ_AR:Ethernet1/0/1", relation="link", target="PE3:Ethernet1/0/0")],
    )
    owners = list(ports.values()) if include_devices else []
    steps = [graph, *(read(COMMAND, d) for d in configs), query(), handoff("e1", *owners)]
    initial = await first_handoff_topology(
        store, monkeypatch, configs, steps, "SZ_AR cannot reach PE3.",
    )
    shown = {n["id"]: n["properties"] for n in members(initial)}
    assert set(shown) == set(ports) | set(ports.values())
    assert edge_ids(initial) == ["e1"]
    for port, owner in ports.items():
        assert shown[port]["device"][0]["value"] == owner
    # Projection adds context, but only explicit handoff references seed the ledger.
    features = {"PE3": "MPLS", "SZ_AR": "BGP"}
    assert rows(store) == [item(d, f, refs=[], note="") for d in owners for f in (None, features[d])]
    assert shown["PE3"]["observed_features"][0]["values"] == ["MPLS"]
    assert shown["SZ_AR"]["observed_features"][0]["values"] == ["BGP"]
    with store.transaction(write=False) as tx:
        assert tx.topology(CASE).nodes["AGG_SW_01"].properties["observed_features"][0].value == "STP"


@pytest.mark.parametrize(("targets", "fault_targets", "expected"), [
    (["B"], [], {"B"}),
    (["p1"], [], {"p1", "B"}),
    (["e1"], [], {"B", "C"}),
    (["e2"], [], {"p1", "p2", "B", "C"}),
    (["p1", "p3"], [], {"p1", "p3", "B"}),
    ([], ["B"], {"B"}),
    (["p1"], ["C"], {"p1", "B", "C"}),
    (["B:unknown"], [], {"B:unknown"}),
    (["p4"], [], {"p4", "D"}),
    ([], [], None),
])
async def test_request_topology_focus(tmp_path, monkeypatch, targets, fault_targets, expected):
    store = SQLiteDomainStore(tmp_path / "focus.db")
    ports = {"p1": "B", "p2": "C", "p3": "b", "p4": "D"}
    graph = record_nodes(
        ["task:question"], *(dict(id=d, type="device") for d in "BCD"),
        *(dict(id=p, type="interface", properties={"device": d}) for p, d in ports.items()),
        dict(id="B:unknown", type="interface"), basis="unresolved", note="Check endpoints.",
        relations=[dict(source=a, relation="link", target=b)
                   for a, b in [("B", "C"), ("p1", "p2"), ("C", "D")]],
    )
    steps = [graph, read(COMMAND, "B"), read(COMMAND, "C"), query(),
             handoff("e1", "e2", "p3", "p4", "B:unknown", "D")]
    hypothesis = {"mechanism": "An ACL on B blocks traffic to C.", "fault_targets": fault_targets}
    request = {"receiver": "HVA", "hypothesis": "H1@1", "targets": targets}
    general = [[("update_hypothesis", {"hypotheses": [hypothesis]})], [("request", request), WAIT]]

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [steps.pop(0)]
        if ctx["capability"] == GDA:
            return general.pop(0) if general else [WAIT]
        return [inconclusive("Q1", "Pending verification."), WAIT]

    captures = {"B": {COMMAND: INITIAL}, "C": {COMMAND: "stp enable\n"}, "D": {COMMAND: "return"}}
    _, wires, _ = await run_captures(store, monkeypatch, respond, captures,
                                     root=SCOPING, question="B cannot reach C.")
    first = next(ctx for ctx in wires if ctx["capability"] == HVA)
    [lookup] = actions(store, "query_topology")
    with store.transaction(write=False) as tx:
        assert tx.instances(CASE)[lookup["actor"]]["capability"] == SCOPING
    message = next(e["message"] for e in first["events"] if "message" in e)
    assert message.get("targets", []) == targets
    top = first["projection"]["topology"]
    shown = {n["id"]: n for n in members(top)}
    assert len(shown) == len(members(top))
    if expected is None:
        assert top["scope"] == "assignment_authorized"
        assert not shown and not edge_ids(top)
        return
    assert top["scope"] == "assignment_authorized" and set(shown) == expected
    assert set(edge_ids(top)) == {e for e, ends in [
        ("e1", {"B", "C"}), ("e2", {"p1", "p2"}), ("e3", {"C", "D"}),
    ] if ends <= expected}
    for device in expected & set(captures):
        properties = shown[device].get("properties", {})
        actual = set(features(properties))
        assert actual == {"B": {"ACL", "OSPF"}, "C": {"STP"}, "D": set()}[device]


async def test_handoff_review_adds_related_device_without_inventing_link(tmp_path, monkeypatch):
    """Q74 shares a newly relevant device even when its physical link is unknown."""
    store = SQLiteDomainStore(tmp_path / "review.db")
    first, peer = "SITE1-SERVERLEAF-02", "SITE1-SERVERLEAF-01"
    configs = {first: "return", peer: "vxlan vni 11\nevpn\n"}
    steps = [nodes(first), read(COMMAND, peer), nodes(peer), query(), handoff(first, peer)]
    initial = await first_handoff_topology(
        store, monkeypatch, configs, steps, "SITE1-SERVERLEAF-02 reports an address conflict and packet loss.",
    )
    shown = {n["id"]: n for n in members(initial)}
    assert set(shown) == {first, peer}
    assert set(features(shown[peer]["properties"])) == {"VXLAN", "EVPN"}
    assert not edge_ids(initial)
    assert rows(store) == [
        item(d, f, refs=[], note="") for d, f in
        [(peer, None), (peer, "EVPN"), (peer, "VXLAN"), (first, None)]
    ]
    with store.transaction(write=False) as tx:
        staged = [e["features"] for e in tx.diagnosis_events(CASE)
                  if e["kind"] == "pending_features" and e["device"] == peer]
        assert staged == [{"VXLAN": ["O1", None], "EVPN": ["O1", None]}, {}]
        assert not tx.pending_features(CASE, peer)


async def test_cli_then_explicit_next_window(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    tail = "nat outbound 2000\nvrrp vrid 1 priority 120\n"
    steps = [nodes("B"), read(COMMAND, "B"), query(),
             ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [8192, 8192 + len(tail)]}),
             query(), handoff("B")]
    snapshots = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            for entry in ctx["projection"]["feedback"]:
                if entry["name"] == "query_topology":
                    props = members(entry)[0]["properties"]
                    snapshots.append(features(props))
            return [steps.pop(0)]
        return [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, {"B": {COMMAND: FIRST + tail}},
                                     root=SCOPING, question="B is unreachable.")
    assert reads == [("B", COMMAND)]
    assert actions(store, "read_cli")[0]["result"]["text"] == FIRST
    assert actions(store, "read_observation")[0]["result"]["text"] == tail
    assert snapshots == [["ACL", "OSPF"], ["ACL", "OSPF", "NAT", "VRRP"]]


@pytest.mark.parametrize("reader", [GDA, HVA])
async def test_cli_delta_and_repeat_during_diagnosis(tmp_path, monkeypatch, reader):
    store = SQLiteDomainStore(tmp_path / "delta.db")
    scoped = COMMAND + " interface Vlanif20"
    captures = {"B": {scoped: "ospf enable 1 area 0\n", COMMAND: "ospf 1\nnat outbound 2000\n"}}
    turns = Counter()
    notices = []
    reports = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [read(scoped, "B")], 2: [nodes("B")], 3: [query()], 4: [handoff("B")]}[n]
        if role == GDA:
            if n == 1:
                props = members(ctx["projection"]["topology"])[0]["properties"]
                assert features(props) == ["OSPF"]
            for event in ctx["events"]:
                if event.get("system", {}).get("kind") == "feature_discovered":
                    notices.append(event["system"])
                if event.get("message", {}).get("primitive") == "REPORT":
                    reports.append(event["message"]["request_id"])
            if reader == HVA:
                if n == 1:
                    return [("update_hypothesis", {"hypotheses": [
                        {"mechanism": "A missing route on B could block return traffic."}]})]
                if n == 2:
                    return [("request", {"receiver": "HVA", "hypothesis": "H1@1"}), WAIT]
                return [WAIT]
        if n <= 2:
            return [read(COMMAND, "B")]
        if role == HVA:
            return [inconclusive("Q1", "Return path not established."), WAIT]
        return [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, captures,
                                     root=SCOPING, question="B is unreachable.")
    assert reads == [("B", scoped), ("B", COMMAND)]
    assert not actions(store, "read_observation") and not actions(store, "inform")
    first, repeat = [e["result"] for e in actions(store, "read_cli")[1:]]
    assert repeat["reused"] and repeat["physical_reads"] == 0
    assert repeat["text"] == first["text"] == captures["B"][COMMAND]
    assert notices == [dict(kind="feature_discovered", device="B", observation_id="O2",
                            added_features=["NAT"])]
    assert reports == (["Q1"] if reader == HVA else [])
    with store.transaction(write=False) as tx:
        props = tx.topology(CASE).nodes["B"].properties
        assert [r.value for r in props["observed_features"]] == ["OSPF", "NAT"]
        assert tx.ledger_entries(CASE, "T0") == [
            item("B", f, refs=[], note="") for f in (None, "NAT", "OSPF")
        ]


@pytest.mark.parametrize("case", ["non_config", "failed", "budget", "index", "unconfirmed"])
async def test_cli_without_confirmed_config(tmp_path, monkeypatch, case):
    store = SQLiteDomainStore(tmp_path / "negative.db")
    command = "display interface brief" if case == "non_config" else COMMAND
    quotas = {"index": {Budget.MODEL_RAW_BYTES: 0}, "budget": {Budget.NETWORK_READ: 0}}
    scanned = []
    monkeypatch.setattr(feature_enrichment, "detect_features", scanned.append)
    if case == "unconfirmed":
        from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

        invoke = OpenAIStructuredModel.invoke

        async def withhold(*args):
            *reply, _ = await invoke(*args)
            return *reply, ()

        monkeypatch.setattr(OpenAIStructuredModel, "invoke", withhold)

    def respond(ctx):
        return [WAIT] if ctx["projection"]["feedback"] else [read(command, "B")]

    output = None if case == "failed" else INITIAL
    _, _, reads = await run_captures(store, monkeypatch, respond, {"B": {command: output}},
                                     quotas={Budget.NETWORK_READ: 1} | quotas.get(case, {}),
                                     question="B is unreachable.")
    event, = actions(store, "read_cli")
    if case == "budget":
        assert event["reason_code"] == "BUDGET_EXHAUSTED" and not reads
    elif case == "index":
        assert event["result"]["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
        assert "text" not in event["result"]
    elif case == "failed":
        assert event["result"]["status"] == "FAILED"
    else:
        assert event["result"]["text"] == INITIAL
    with store.transaction(write=False) as tx:
        assert not tx.pending_features(CASE, "B")
        assert not any(e["kind"] == "feature_discovered" for e in tx.diagnosis_events(CASE))
    assert not scanned


async def test_reread_detects_features_without_another_archive_scan(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "visible.db")
    scanned = []
    detect = feature_enrichment.detect_features

    def trace(text):
        scanned.append(text)
        return detect(text)

    monkeypatch.setattr(feature_enrichment, "detect_features", trace)
    steps = [read(COMMAND, "B"), ("read_observation", {"purpose": "Verify output.", "observation": "O1"})]

    def respond(ctx):
        return [steps.pop(0)] if steps else [WAIT]

    await run_captures(store, monkeypatch, respond, {"B": {COMMAND: INITIAL}},
                       question="B is unreachable.")
    result = actions(store, "read_observation")[0]["result"]
    assert result["status"] == "OK" and result["text"] == INITIAL and result["_redelivered"]
    assert scanned == [INITIAL, INITIAL]
    with store.transaction(write=False) as tx:
        used = tx.budget(CASE)[1].used
        assert used[Budget.NETWORK_READ] == 1
        assert used[Budget.ARCHIVE_SCAN_BYTES] == len(INITIAL.encode())
        assert used[Budget.MODEL_RAW_BYTES] == len(INITIAL.encode())


@pytest.mark.parametrize("feature", [None, "OSPF", "Routing"])
async def test_explicit_enrollment_fills_known_features(tmp_path, monkeypatch, feature):
    store = SQLiteDomainStore(tmp_path / "enroll.db")
    steps = [nodes("B", "C"), read(COMMAND, "B"), query(), handoff("C")]
    chosen = item("B", feature, "INVESTIGATING", note="Check return path.")

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [steps.pop(0)]
        if not actions(store):
            assert rows(store) == [item("C", refs=[], note="")]
            return [update(chosen, item("UNKNOWN")), update(chosen)]
        if len(actions(store)) == 2:
            key = actions(store)[1]["feedback"]["created"][0]["item_id"]
            return [update(dict(item_id=key, status=chosen["status"], note=chosen["note"]))]
        return [WAIT]

    captures = {"B": {COMMAND: INITIAL}, "C": {COMMAND: "return"}}
    await run_captures(store, monkeypatch, respond, captures,
                       root=SCOPING, question="B cannot reach C.")
    rejected, first, repeated = actions(store)
    assert rejected["feedback"]["status"] == "FAILED"
    keys = [None, "ACL", "OSPF"] + (["Routing"] if feature == "Routing" else [])
    assert first["feedback"]["status"] == "UPDATED"
    assert repeated["feedback"]["status"] == "UNCHANGED"
    assert rows(store) == [
        dict(chosen, refs=[]) if f == feature else item("B", f, refs=[], note="") for f in keys
    ] + [item("C", refs=[], note="")]


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("outer", [False, True])
async def test_live_retry_is_bounded_and_does_not_reread(tmp_path, monkeypatch, persistent, outer):
    store = SQLiteDomainStore(tmp_path / "retry.db")
    steps = [nodes("B"), query(), handoff("B"), read(COMMAND, "B"), query(), query()]
    module, name = ((history, "confirmed_features") if outer
                    else (feature_enrichment, "detect_features"))
    detect = getattr(module, name)
    scans = []

    def faulty(*args, **kwargs):
        scans.append(args[-1])
        if persistent or len(scans) == 1:
            raise RuntimeError("detector unavailable")
        return detect(*args, **kwargs)

    monkeypatch.setattr(module, name, faulty)

    def respond(ctx):
        return [steps.pop(0)] if steps else [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, {"B": {COMMAND: INITIAL}},
                                     root=SCOPING, question="B is unreachable.")
    assert reads == [("B", COMMAND)] and len(scans) == 2
    assert scans[0] == scans[1]
    if not outer:
        assert scans[0] == INITIAL
    with store.transaction(write=False) as tx:
        actor, _ = tx.execution(CASE)
        windows, staged = tx.feature_backlog(CASE)
        assert not staged and len(windows.get(actor, ())) == int(persistent)
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == len(INITIAL.encode())
        assert [r["feature"] for r in tx.ledger_entries(CASE, "T0")] == (
            [None] if persistent else [None, "ACL", "OSPF"]
        )
        notices = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "feature_discovered"]
        assert len(notices) == int(not persistent)
