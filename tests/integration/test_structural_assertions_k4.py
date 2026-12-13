"""K4 production HTTP/SQLite witnesses; never contacts a provider or device.

C07 reads exact old HTTP capture blobs into a fresh Case and earns fresh
receipts through the real Host. The old Case's SQLite and receipt state are
not loaded. The independent novel semantics fixture is explicitly synthetic.
"""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime
from gda_fixtures import sdk_feedback

from anthill.workbench.projection import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.contracts.paths import PathResult
from anthill.contracts.relations import RelationOrigin
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment


ROOT = Path(__file__).resolve().parents[2]
Q37 = ROOT / "CTBench_question" / "37"
SUPPLEMENT = ROOT / ".anthill/ctbench/20261209-213252-Q37"
P7_CORE = ROOT / ".anthill/ctbench/c0-p7-live-20261209/run-01"
CORE = "CORE_SW_01"
FW = "FW_01"
MONITOR = "MONITOR_01"
RIB = "display ip routing-table"
OSPF = "display ospf peer"
CONFIG = "display current-configuration"
SYNTHETIC_CONFIG = "display interface brief"
C07_RELATION = "reported_ospf_control_association"
NOVEL_RELATION = "emits_backoff_beacon_to"
OFFLINE_ORIGIN = "https://fixture.invalid/v1"
QUOTAS = {BudgetResource.NETWORK_READ: 24, BudgetResource.LLM_CALL: 36,
          BudgetResource.EVIDENCE_ACCESS: 64, BudgetResource.ARCHIVE_SCAN_BYTES: 64 << 20,
          BudgetResource.MODEL_RAW_BYTES: 128 << 10, BudgetResource.SCOPE_PIVOT: 2}


@dataclass(frozen=True)
class FrozenCapture:
    archive: Path
    case_digest: str
    http_digest: str
    stdout_digest: str
    stdout_bytes: int

    def body(self) -> bytes:
        path = self.archive / "state.sqlite3.raw_outputs" / self.case_digest / "sha256" / (
            self.http_digest[:2]
        ) / self.http_digest
        if not path.is_file():
            pytest.skip(f"Required authentic CTBench HTTP blob missing: {path.relative_to(ROOT)}")
        raw = path.read_bytes()
        assert sha256(raw).hexdigest() == self.http_digest
        output = json.loads(raw)["result"].encode()
        assert len(output) == self.stdout_bytes
        assert sha256(output).hexdigest() == self.stdout_digest
        return raw


SUPPLEMENT_CASE_DIGEST = "c6fe9c35a91c892c848f2c08ac9113ef25f546e8a6314b38c9cf8f5fed622f8d"
C07 = {
    (CORE, OSPF): FrozenCapture(
        SUPPLEMENT, SUPPLEMENT_CASE_DIGEST,
        "c5dba29da7ab1680d15651e965fe828b520c0ae4fcace9b0713a692e4a03e134",
        "625acf4e4410287e662d60ccd2b80282343fe2a9c3674799379f792da693fa91", 3908,
    ),
    (FW, CONFIG): FrozenCapture(
        SUPPLEMENT, SUPPLEMENT_CASE_DIGEST,
        "338fb113c2a5de8b2eb9a83f842bf69b65f5326a2bd7225974fd2c5939ca62bc",
        "c0189ffc19b6e1b7d70cd5570900179f5a71a69f36cb9afce367053f45e9570b", 9245,
    ),
    (FW, RIB): FrozenCapture(
        SUPPLEMENT, SUPPLEMENT_CASE_DIGEST,
        "8c826e956dd9ce54e590b5fe8fd4b0af14abec54a5bcfff488129ab15b822c95",
        "ff1edba7d548ee36d1c1dfd46100c7c94e75a2fa2415badd1b511be3a8601e29", 4437,
    ),
}
CORE_RIB = FrozenCapture(
    P7_CORE, "1cfe1b7fe89aaaf5a759400eda8ed3b693ac0652c9bf5d7773374c4ec2ce679b",
    "6e741df163c0b378c6e19389f8d0a871b38881745a25209e968abc3683203a7c",
    "687a828f574987f9946e551da06a92612c245848a6ccbafa27e9e76ea986cde0", 6428,
)


def synthetic_body(device, command, text):
    return json.dumps({
        "status": "success", "device_name": device, "command_executed": command, "result": text,
    }).encode()


class ReplayOnly(CTBenchClient):
    def __init__(self, *, question, devices, envelopes):
        self.question = question
        self.devices = sorted(devices)
        self.envelopes = envelopes
        self.calls = []

    async def request(self, path, payload=None):
        if path == "/ip/health":
            return HTTPReply(200, b'{"status":"ok"}')
        if path == "/ip/api/agent/get_devices_list":
            assert payload == {"question_id": self.question}
            return HTTPReply(200, json.dumps({
                "status": "success", "question_id": self.question, "devices": self.devices,
                "device_count": len(self.devices),
            }).encode())
        assert path == "/ip/api/agent/execute" and payload["question_number"] == self.question
        actual = payload["device_name"], payload["command"]
        key = actual[0].upper(), actual[1]
        parsed = json.loads(self.envelopes[key])
        assert (parsed["device_name"], parsed["command_executed"]) == actual
        self.calls.append(key)
        return HTTPReply(200, self.envelopes[key])


def locus(device, kind, name):
    return f"{device} {kind} {name}"


def canonical_interface(device, name):
    return {"object_type": "INTERFACE", "identity": {"device": device, "name": name}}


def observe(device, command):
    return "observe", {"device": device, "command": command, "purpose": "Observe local network structure."}


def open_relation(subject, label, target, basis, reason):
    return {"subject": subject, "relation": label, "target": target,
            "basis_refs": basis, "reason": reason}


def open_edges(value, label):
    """Select only actual typed OPEN relationships carrying this exact label."""
    if isinstance(value, list):
        return [edge for x in value for edge in open_edges(x, label)]
    if not isinstance(value, dict):
        return []
    semantics = value.get("open_semantics")
    if value.get("relation_type") == "OPEN" and isinstance(semantics, dict) and semantics.get("label") == label:
        return [value]
    return [edge for x in value.values() for edge in open_edges(x, label)]


def current_feedback(wire):
    return list(sdk_feedback(wire["messages"]).values())


def workbench(wire):
    return json.loads(wire["messages"][-1]["content"])


class ScriptedProvider:
    """Capture actual HTTP, issue only independent controlled replies."""
    def __init__(self, steps, *, expected_host="fixture.invalid"):
        self.steps = steps
        self.expected_host = expected_host
        self.attempts = []
        self.turns = Counter()
        self.errors = []

    def __call__(self, request):
        try:
            assert request.method == "POST" and request.url.host == self.expected_host
            wire = json.loads(request.content)
            first = wire["messages"][0]["content"]
            role = (
                "initialize" if "tools" not in wire else
                "scoping" if first.startswith("# Scoping Agent") else
                "gda" if first.startswith("# General Diagnosis Agent") else "other"
            )
            self.turns[role] += 1
            self.attempts.append((role, sha256(request.content).hexdigest(), wire))
            if role == "initialize":
                return runtime.completion(content={
                    "goal": {"symptoms": [{"symptom_id": "s1", "description": "Check reported structure."}]},
                    "seed_hints": [],
                })
            calls = self.steps(role, self.turns[role], wire)
            tools = {x["function"]["name"] for x in wire["tools"]}
            assert all(name in tools for name, _ in calls)
            reply = runtime.completion(calls=[{
                "id": f"k4-{role}-{self.turns[role]}-{index}",
                "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
            } for index, (name, args) in enumerate(calls)])
            return reply
        except Exception as exc:
            self.errors.append(exc)
            raise

    def require_transport_evidence(self, result):
        if self.errors:
            raise self.errors[0]
        starts = [row for row in runtime.events(result, "llm_started") if row.get("sdk_body_sha256")]
        assert [row["sdk_body_sha256"] for row in starts] == [digest for _, digest, _ in self.attempts]


def collect_windows(wire, received):
    for row in material_ranges(workbench(wire)):
        key = row["device"], row["command"], row["start_byte"]
        received[key] = row


def receipt(received, device, command, start=0):
    return received[(device, command, start)]["source_ref"]


def assert_committed_reads(result, store, replay):
    with store.transaction(write=False) as tx:
        rows = tx.observations(result.case_id)
        assert [(row.device, row.request.args["command"]) for row in rows] == replay.calls
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == len(rows)
        assert not budget.reservations
    archive = store.raw_outputs(result.case_id)
    for row in rows:
        [stdout] = [ref for ref in row.raw_output_refs if ref.stream == "stdout"]
        actual = archive.read_capture(stdout.digest, stdout.captured_bytes, account=lambda _: None)
        observed = replay.envelopes[(row.device, row.request.args["command"])]
        assert actual == json.loads(observed)["result"].encode()
        assert row.payload["http_body_sha256"] == sha256(observed).hexdigest()


def native_aggregate(wire, *, expected_id):
    """Inspect only the one actual Tool response of the selected native Call."""
    messages = wire["messages"]
    assistant_index = max(i for i, m in enumerate(messages) if m["role"] == "assistant")
    assistant = messages[assistant_index]
    [call] = assistant["tool_calls"]
    assert call["id"] == expected_id and call["function"]["name"] == "structure_update"
    [tool] = [m for m in messages[assistant_index + 1:-1] if m["role"] == "tool"]
    assert tool["tool_call_id"] == expected_id
    aggregate = json.loads(tool["content"])
    return json.loads(call["function"]["arguments"]), aggregate


def assert_open_sources(edge, *, index, expected_id, eligible_refs):
    assert edge.directed and edge.relation_type == "OPEN"
    [source] = edge.sources
    assert source.origin is RelationOrigin.AGENT_PROPOSED
    assert source.validation is None
    assert set(source.refs) <= set(eligible_refs) and source.refs
    assert source.producer is not None
    assert source.producer.index == index and source.producer.tool_call_id == expected_id
    assert source.producer.actor.startswith("diagnosis.scoping:")


async def test_k4_c07_real_ospf_submits_with_new_actor_receipts_and_reaches_gda(tmp_path, monkeypatch):
    """C07/T07: use only three preapproved real captures, never old business state."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    envelopes = {key: capture.body() for key, capture in C07.items()}
    archive_trace = SUPPLEMENT / (SUPPLEMENT.name + ".json")
    if not archive_trace.is_file():
        pytest.skip("Historical receipt index required to prove disjoint receipt identities")
    original_receipts = {
        event["payload"]["receipt_id"]
        for event in json.loads(archive_trace.read_bytes())["diagnosis_trace"]
        if event["kind"] == "evidence_window_delivered"
    }
    assert original_receipts
    production_replay = ReplayOnly(
        question=37, devices=tuple(p.name for p in Q37.iterdir() if p.is_dir()), envelopes=envelopes,
    )
    environment = CTBenchEnvironment.from_captures(production_replay, 37, Q37)
    case = CTBenchCase.load(Q37.parent / "q37_full_question_information.json")
    store = SQLiteDomainStore(tmp_path / "c07.sqlite3")
    received = {}
    asserted_refs = []
    ce = locus(CORE, "interface", "Vlanif201")
    fw = locus(FW, "interface", "Eth-Trunk2")
    relations = {"mode": "GET_RELATIONS", "relation_type": f"open:{C07_RELATION}"}
    path = {"mode": "FIND_PATH", "path_query": {
        "kind": "STRUCTURAL", "start": canonical_interface(CORE, "Vlanif201"),
        "target": canonical_interface(FW, "Eth-Trunk2"),
    }}

    def reply(role, turn, wire):
        if role == "gda":
            if turn == 1:
                # Handoff's authorization supplies a view, not Scoping's
                # receipt identities or authority to dereference them.
                pack = workbench(wire)
                assert open_edges(pack, C07_RELATION)
                assert set(asserted_refs).isdisjoint({
                    row.get("source_ref") for row in material_ranges(pack)
                })
                return [("explore", relations)]
            assert turn == 2
            query = workbench(wire)["context_pack"]["evidence_access_feedback"]
            assert query["mode"] == "GET_RELATIONS" and query["status"] == "OK"
            assert open_edges(query, C07_RELATION)
            return [("respond", {"decision": "abstain", "summary": "Control association is not an RCA."})]
        assert role == "scoping"
        collect_windows(wire, received)
        if turn == 1:
            return [observe(*key) for key in envelopes]
        if turn == 2:
            assert "10.1.200.1" in received[(FW, CONFIG, 0)]["text"]
            obs = received[(FW, CONFIG, 0)]["ref"]
            return [("look", {"request": {
                "operation": "restore", "observation_ids": [obs], "stream": "stdout",
                "byte_range": [4096, 8192],
            }})]
        if turn == 3:
            [restore] = current_feedback(wire)
            assert restore["evidence_access_feedback"]["status"] == "ALREADY_IN_CONTEXT"
            peer = received[(CORE, OSPF, 0)]["text"]
            owed = received[(FW, CONFIG, 4096)]["text"]
            route = received[(FW, RIB, 0)]["text"]
            assert all(value in peer for value in ("Vlanif201", "10.1.200.1", "10.1.254.3", "Full"))
            assert "ospf 1 router-id 10.1.254.3" in owed
            assert "10.1.200.1/32" in route and "Eth-Trunk2" in route
            asserted_refs.extend([receipt(received, CORE, OSPF), receipt(received, FW, CONFIG),
                                  receipt(received, FW, CONFIG, 4096), receipt(received, FW, RIB)])
            assert len(set(asserted_refs)) == 4
            return [("structure_update", {"assertions": [open_relation(
                ce, C07_RELATION, fw, asserted_refs,
                "CORE reports its area-0 Full peer on Vlanif201. The FW configuration and local RIB "
                "identify Eth-Trunk2 at the peer address and the FW process has the reported router ID. "
                "This is an OSPF control-plane association, not a physical or forwarding link.",
            )]})]
        if turn == 4:
            args, aggregate = native_aggregate(wire, expected_id="k4-scoping-3-0")
            assert args["assertions"][0]["basis_refs"] == asserted_refs
            assert aggregate["status"] == "COMPLETED"
            [outcome] = aggregate["results"]
            assert outcome["outcome"] == "WRITTEN" and outcome["assurance"] == "GROUNDED_INTERPRETATION"
            assert open_edges(workbench(wire), C07_RELATION)
            return [("explore", relations)]
        if turn == 5:
            assert open_edges(current_feedback(wire), C07_RELATION)
            return [("explore", path)]
        assert turn == 6
        [feedback] = current_feedback(wire)
        result = PathResult.model_validate(feedback["evidence_access_feedback"]["path_result"])
        assert result.completeness != "COMPLETE" and not any(p.reaches_target for p in result.paths)
        return [("handoff", {"handoff_readiness": "PARTIAL", "unresolved_premises": [{
            "premise": "Only a reported control-plane association is established.",
            "impact_on_diagnosis": "Do not claim an actual forwarding path.",
        }]})]

    provider = ScriptedProvider(reply)
    real_sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: real_sdk(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    result = await _diagnose(SimpleNamespace(model="fixture"), case, store, {
        "OPENAI_API_KEY": "k4-no-live-provider-credential-fixture", "OPENAI_BASE_URL": OFFLINE_ORIGIN,
        "ANTHILL_DEEPSEEK_THINKING": "false",
    }, environment, "case:ctbench-q37:k4-c07-", quotas=QUOTAS)
    provider.require_transport_evidence(result)
    assert provider.turns == {"scoping": 6, "gda": 2}
    assert result.diagnostic_decision == "abstain", result.termination
    assert production_replay.calls == list(envelopes)
    assert_committed_reads(result, store, production_replay)

    [scope_result] = runtime.events(result, "scoping_result")
    delivered = runtime.events(result, "evidence_window_delivered")
    current = {f"receipt:{row['receipt_id']}": row for row in delivered}
    index = stored_material(store, result.case_id)
    asserted_refs = [index[ref] for ref in asserted_refs]
    assert set(asserted_refs) <= current.keys()
    for ref in asserted_refs:
        row = current[ref]
        assert row["actor"].startswith("diagnosis.scoping:")
        assert scope_result["delegation_id"] in row["actor"]
        assert row["receipt_id"] not in original_receipts
    assert [(current[ref]["start_byte"], current[ref]["end_byte"]) for ref in asserted_refs] == [
        (0, 3908), (0, 4096), (4096, 8192), (0, 4096),
    ]
    # This fresh actor's initial auto delivery fit all four needed ranges;
    # the explicit follow-up restore simply reused the effective visibility.
    assert len({current[ref]["invocation"] for ref in asserted_refs}) == 1
    for ref in asserted_refs:
        delivered_invocation = current[ref]["invocation"]
        assert any(row["invocation"] == delivered_invocation for row in
                   runtime.events(result, "model_response_acknowledged"))
        assert any(row["invocation"] == delivered_invocation and current[ref]["receipt_id"] in row["receipt_ids"]
                   for row in runtime.events(result, "evidence_working_set_confirmed"))

    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
    [edge] = [edge for edge in graph.edges.values() if edge.relation_label == f"open:{C07_RELATION}"]
    assert graph.nodes[edge.source].object.identity == {"device": CORE, "name": "Vlanif201"}
    assert graph.nodes[edge.target].object.identity == {"device": FW, "name": "Eth-Trunk2"}
    assert_open_sources(edge, index=0, expected_id="k4-scoping-3-0", eligible_refs=asserted_refs)
    print(json.dumps({
        "fixture": "C07-real-captured-HTTP", "physical_reads": len(production_replay.calls),
        "provider_requests_offline": [digest for _, digest, _ in provider.attempts],
        "new_receipts": len(asserted_refs), "prior_actor_receipts_used": 0,
        "stored_relation": edge.relation_label, "real_model_or_device_requests": 0,
    }))


async def test_k4_mixed_known_true_false_withheld_and_unanticipated_open_relation(tmp_path, monkeypatch):
    """T05/T19/T25: one aggregate, strict rejection, and genuinely open writes."""
    core_route = CORE_RIB.body()
    # These two explicit CLI bodies are synthetic. The real CORE RIB above is
    # used only for route verification, not to impute synthetic topology to Q37.
    source_body = synthetic_body("Core_SW_01", SYNTHETIC_CONFIG, (
        "Local service inventory: maintenance horizon Rollover-Blue is configured and active.\n"
        "Rollover-Blue emits a backoff beacon to MONITOR_01 signal mailbox Meter-A.\n"
        "Signal mailbox Withheld-Meter is only a not-yet-confirmed proposed recipient.\n"
    ))
    target_body = synthetic_body(MONITOR, SYNTHETIC_CONFIG, (
        "Local service inventory: signal mailbox Meter-A is configured and active.\n"
        "Meter-A receives Rollover-Blue maintenance backoff beacons from CORE_SW_01.\n"
    ))
    envelopes = {(CORE, RIB): core_route, (CORE, SYNTHETIC_CONFIG): source_body,
                 (MONITOR, SYNTHETIC_CONFIG): target_body}
    replay = ReplayOnly(question=1, devices=("Core_SW_01", MONITOR), envelopes=envelopes)
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        replay, 1, {CORE: (RIB, SYNTHETIC_CONFIG), MONITOR: (SYNTHETIC_CONFIG,)},
    ))
    received = {}
    refs = []
    first_proposal = []
    real_route = {"prefix": "0.0.0.0/0", "next_hop": "10.1.200.5", "interface": "Vlanif202"}
    exporter = locus(CORE, "maintenance_horizon", "Rollover-Blue")
    sink = locus(MONITOR, "signal_mailbox", "Meter-A")
    withheld = locus(MONITOR, "signal_mailbox", "Withheld-Meter")
    selector = {"mode": "GET_RELATIONS", "relation_type": f"open:{NOVEL_RELATION}"}

    def reply(role, turn, wire):
        if role == "gda":
            assert turn == 1 and open_edges(workbench(wire), NOVEL_RELATION)
            return [("respond", {"decision": "abstain", "summary": "Report only scoped structure."})]
        assert role == "scoping"
        collect_windows(wire, received)
        if turn == 1:
            schema = next(t["function"]["parameters"] for t in wire["tools"]
                          if t["function"]["name"] == "structure_update")
            assert set(schema["properties"]) == {"assertions"}
            assert schema["properties"]["assertions"]["maxItems"] == 4
            return [observe(*key) for key in envelopes]
        if turn == 2:
            route_basis = receipt(received, CORE, RIB)
            refs.extend([receipt(received, CORE, SYNTHETIC_CONFIG),
                         receipt(received, MONITOR, SYNTHETIC_CONFIG)])
            corrected = {"subject": locus(CORE, "interface", "Vlanif202"),
                         "attributes": {"reported_route": real_route}, "basis_refs": [route_basis]}
            false = {**corrected, "attributes": {"reported_route": {**real_route, "next_hop": "10.1.200.252"}}}
            missing = open_relation(
                exporter, NOVEL_RELATION, withheld, refs[:1],
                "Only a sender mention is available; there is no actual receiver-side presence record.",
            )
            actual = open_relation(exporter, NOVEL_RELATION, sink, refs, (
                "The sender inventory shows the active horizon and identifies the receiving mailbox. "
                "The independent receiving inventory explicitly records its active mailbox and the same sender."
            ))
            first_proposal.extend([corrected, false, missing, actual])
            return [("structure_update", {"assertions": first_proposal})]
        if turn == 3:
            args, aggregate = native_aggregate(wire, expected_id="k4-scoping-2-0")
            assert args["assertions"] == first_proposal
            assert aggregate["status"] == "PARTIAL"
            results = aggregate["results"]
            assert [row["index"] for row in results] == [0, 1, 2, 3]
            assert results[0]["outcome"] == "ALREADY_EXISTS"
            assert results[1]["outcome"] == "INSUFFICIENT_BASIS"
            assert results[2]["outcome"] in {"INVALID_RELATION", "INSUFFICIENT_BASIS"}
            assert all("refs" not in row and "changes" not in row for row in results[1:3])
            assert results[3]["outcome"] == "WRITTEN"
            assert results[3]["assurance"] == "GROUNDED_INTERPRETATION"
            assert open_edges(workbench(wire), NOVEL_RELATION)
            return [("explore", selector)]
        assert turn == 4
        assert open_edges(current_feedback(wire), NOVEL_RELATION)
        return [("handoff", {"handoff_readiness": "PARTIAL", "unresolved_premises": [{
            "premise": "No withheld receiver is established.",
            "impact_on_diagnosis": "The receiver cannot be treated as a known path segment.",
        }]})]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE, MONITOR), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=8, max_reads=8, case_reserve=()), quotas=QUOTAS,
        question=f"Understand local forwarding context and structural reports on {CORE} and {MONITOR}.",
    )
    provider.require_transport_evidence(result)
    assert result.diagnostic_decision == "abstain", result.termination
    assert replay.calls == list(envelopes)
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        private_index = tx.diagnosis_events(result.case_id)
    [edge] = [edge for edge in graph.edges.values() if edge.relation_label == f"open:{NOVEL_RELATION}"]
    index = stored_material(store, result.case_id)
    refs = [index[ref] for ref in refs]
    assert_open_sources(edge, index=3, expected_id="k4-scoping-2-0", eligible_refs=refs)
    source = graph.nodes[edge.source].object
    target = graph.nodes[edge.target].object
    assert (source.object_type, source.domain_type, source.identity) == (
        "OPEN", "maintenance_horizon", {"device": CORE, "local_id": "Rollover-Blue"},
    )
    assert (target.object_type, target.domain_type, target.identity) == (
        "OPEN", "signal_mailbox", {"device": MONITOR, "local_id": "Meter-A"},
    )
    assert all(node.object.identity.get("local_id") != "Withheld-Meter" for node in graph.nodes.values())
    [interface] = [row for row in graph.nodes.values()
                   if row.object.identity == {"device": CORE, "name": "Vlanif202"}]
    routes = [row.value.model_dump() for row in graph.route_observations(interface.id)]
    assert any(item["prefix"] == "0.0.0.0/0" and item["next_hop"] == "10.1.200.5" for item in routes)
    assert all(item.get("next_hop") != "10.1.200.252" for item in routes)
    true_index = [row["payload"] for row in private_index if row["kind"] == "scoping_structural_assertion_committed"]
    assert [row["index"] for row in true_index] == [3]
    assert true_index[0]["tool_call_id"] == "k4-scoping-2-0"
    assert set(true_index[0]["topology_refs"]) == {edge.id, edge.source, edge.target}
    item_events = runtime.events(result, "scoping_interaction_structure_item_outcome")
    assert [row["item_index"] for row in item_events] == [0, 1, 2, 3]
    private = tmp_path / "p01.db.model_debug"
    canonical = []
    for row in item_events:
        assert row["tool_call_id"] == "k4-scoping-2-0" and row["record"]["status"] == "SAVED"
        raw = (private / row["record"]["ref"]).read_bytes()
        assert sha256(raw).hexdigest() == row["record"]["record_sha256"]
        canonical.append(json.loads(raw)["payload"]["result"])
    _, _, round3 = [entry for entry in provider.attempts if entry[0] == "scoping"][2]
    assert native_aggregate(round3, expected_id="k4-scoping-2-0")[1]["results"] == canonical
    print(json.dumps({
        "fixture": "mixed-real-route-and-independent-synthetic-open-relation",
        "physical_reads": len(replay.calls), "provider_requests_offline": [
            digest for _, digest, _ in provider.attempts
        ], "stored_relation": edge.relation_label, "real_model_or_device_requests": 0,
    }))




async def test_k4_private_item_fault_keeps_committed_sqlite_prefix_without_next_http(tmp_path, monkeypatch):
    """T14: private write fails after the second real commit, not before it."""
    from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive

    devices = ("POLL_A", "POLL_B")
    labels = ("suppression_acknowledges", "operator_window_notifies", "manual_clock_beacon_for")
    envelopes = {
        ("POLL_A", SYNTHETIC_CONFIG): synthetic_body("POLL_A", SYNTHETIC_CONFIG, (
            "Standalone monitor anchor Monitor-North exists and is active.\n"
            "Monitor-North acknowledges suppression, notifies operator windows, and emits a manual clock "
            "beacon for POLL_B timer anchor Timer-South.\n"
        )),
        ("POLL_B", SYNTHETIC_CONFIG): synthetic_body("POLL_B", SYNTHETIC_CONFIG, (
            "Standalone timer anchor Timer-South exists and is active.\n"
            "Timer-South independently records the POLL_A Monitor-North acknowledgments, "
            "operator-window notifications and manual clock beacons.\n"
        )),
    }
    replay = ReplayOnly(question=1, devices=devices, envelopes=envelopes)
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        replay, 1, dict.fromkeys(devices, (SYNTHETIC_CONFIG,)),
    ))
    real_write = LocalModelDebugArchive.write_scoping_interaction
    writes = []
    injected = []

    def fail_second(archive, kind, binding, payload):
        if kind == "structure_item_outcome":
            writes.append((binding["tool_call_id"], binding["item_index"], payload["result"]["outcome"]))
            if binding["item_index"] == 1:
                injected.append(binding["invocation"])
                raise OSError("injected K4 private item write failure")
        return real_write(archive, kind, binding, payload)

    monkeypatch.setattr(LocalModelDebugArchive, "write_scoping_interaction", fail_second)
    received = {}

    def reply(role, turn, wire):
        assert role == "scoping" and turn in {1, 2}
        if turn == 1:
            return [observe(*key) for key in envelopes]
        collect_windows(wire, received)
        basis = [receipt(received, device, SYNTHETIC_CONFIG) for device in devices]
        return [("structure_update", {"assertions": [
            open_relation(
                locus("POLL_A", "monitor_anchor", "Monitor-North"), label,
                locus("POLL_B", "timer_anchor", "Timer-South"), basis,
                "Both endpoint inventories independently identify the provisioned objects and this signal.",
            )
            for label in labels
        ]})]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=devices, operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=8, max_reads=8, case_reserve=()), quotas=QUOTAS,
        question="Inspect the reported structure at POLL_A and POLL_B.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 2 and not provider.turns["gda"]
    assert result.termination["stop_code"] == "SCOPING_INTERACTION_RECORD_FAILED"
    expected = "k4-scoping-2-0"
    assert writes == [(expected, 0, "WRITTEN"), (expected, 1, "WRITTEN")]
    [invocation] = injected
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        persisted = tx.diagnosis_events(result.case_id)
    assert len(graph.nodes) == 2
    assert {edge.relation_label for edge in graph.edges.values()} == {f"open:{label}" for label in labels[:2]}
    for edge in graph.edges.values():
        [source] = edge.sources
        assert source.producer is not None
        assert source.producer.tool_call_id == expected and source.producer.invocation == invocation
    index = [row["payload"] for row in persisted if row["kind"] == "scoping_structural_assertion_committed"]
    assert [(row["tool_call_id"], row["invocation"], row["index"]) for row in index] == [
        (expected, invocation, 0), (expected, invocation, 1),
    ]
    saved, failed = runtime.events(result, "scoping_interaction_structure_item_outcome")
    assert saved["item_index"] == 0 and saved["record"]["status"] == "SAVED"
    assert failed["item_index"] == 1 and failed["record"] == {"status": "UNAVAILABLE"}
    assert all(row["tool_call_id"] == expected and row["invocation"] == invocation for row in (saved, failed))
    [gap] = runtime.events(result, "scoping_assertion_record_gap")
    assert gap["tool_call_id"] == expected and gap["item_index"] == 1
    assert gap["outcome"] == "WRITTEN" and gap["unexecuted_from"] == 2
    assert not [row for row in runtime.events(result, "scoping_interaction_tool_outcome")
                if row.get("tool_call_id") == expected]
    assert not [msg for _, _, wire in provider.attempts for msg in wire["messages"]
                if msg.get("role") == "tool" and msg.get("tool_call_id") == expected]
    assert "injected K4 private item write failure" not in json.dumps(result.diagnosis_trace)
    assert replay.calls == list(envelopes)
    assert_committed_reads(result, store, replay)


async def test_k4_real_default_route_gap_is_repaired_through_native_item(tmp_path, monkeypatch):
    """T01b: suppress a single parser insert in an isolated new DB; repair it from its real receipt."""
    from anthill.network.cli_topology import source_locator
    from anthill.case.orchestration import read_coordinator
    from anthill.contracts.relations import RouteNextHopRef

    envelopes = {(CORE, RIB): CORE_RIB.body()}
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes=envelopes)
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (RIB,)}))
    original_extract = read_coordinator.extract_cli_topology
    omitted = []

    def omit_only_parser_default(observation, archive):
        kept = []
        for relation, attrs, material in original_extract(observation, archive):
            target = getattr(relation, "target_object", None)
            if (
                isinstance(target, RouteNextHopRef) and target.observer == CORE
                and target.out_interface == "Vlanif202" and target.routing_context == "default"
                and target.prefix == "0.0.0.0/0" and target.next_hop == "10.1.200.5"
                and material.origin is RelationOrigin.OBSERVATION_DERIVED
            ):
                omitted.append(target.model_dump(mode="json", exclude_none=True))
            else:
                kept.append((relation, attrs, material))
        return tuple(kept)

    monkeypatch.setattr(read_coordinator, "extract_cli_topology", omit_only_parser_default)
    source_node = None
    received = {}
    original_rows = []
    item_id = "k4-scoping-2-0"

    def target_node(rows):
        return next(row for row in rows if row["object"]["identity"] == {"device": CORE, "name": "Vlanif202"})

    def reply(role, turn, wire):
        nonlocal source_node
        assert role == "scoping" and turn <= 4
        collect_windows(wire, received)
        if turn == 1:
            return [observe(CORE, RIB)]
        if turn == 2:
            assert len(omitted) == 1
            before = SQLiteDomainStore(tmp_path / "p01.db", read_only=True)
            with before.transaction(write=False) as tx:
                pool = tx.topology("case:p01")
                [original] = [node for node in pool.nodes.values()
                              if node.object.identity == {"device": CORE, "name": "Vlanif202"}]
                original_rows.extend(pool.route_observations(original.id))
                source_node = original.id
            assert len(original_rows) == 3
            assert all(row.value.prefix != "0.0.0.0/0" for row in original_rows)
            return [("structure_update", {"assertions": [{
                "subject": locus(CORE, "interface", "Vlanif202"),
                "attributes": {"reported_route": {
                    "prefix": "0.0.0.0/0", "next_hop": "10.1.200.5", "interface": "Vlanif202",
                }},
                "basis_refs": [receipt(received, CORE, RIB)],
            }]})]
        if turn == 3:
            _, aggregate = native_aggregate(wire, expected_id=item_id)
            [outcome] = aggregate["results"]
            assert aggregate["status"] == "COMPLETED" and outcome["outcome"] == "WRITTEN"
            assert outcome["assurance"] == "DETERMINISTIC" and set(outcome["changes"]) == {"STRUCTURE", "SOURCE"}
            node = target_node(workbench(wire)["context_pack"]["topology"]["nodes"])
            assert node["id"] == source_node
            [edge_id] = [ref for ref in outcome["refs"] if ref.startswith("topology:edge:")]
            return [("explore", {"mode": "GET_RELATION_DETAIL", "relation_ref": edge_id})]
        [feedback] = current_feedback(wire)
        [route] = [row for row in feedback["evidence_access_feedback"]["edges"]
                   if row["destination_prefix"] == "0.0.0.0/0"]
        [support] = route["sources"]
        assert route["next_hop"] == "10.1.200.5"
        assert support["origin"] == "AGENT_PROPOSED"
        assert support["validation_rule"] and "next_hop" in support["validated_fields"]
        assert "producer" not in support and "locators" not in support
        return [("handoff", {"handoff_readiness": "PARTIAL", "unresolved_premises": [{
            "premise": "Forwarding remains unverified.", "impact_on_diagnosis": "No confirmed data-plane path.",
        }]})]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=8, max_reads=8, case_reserve=()), quotas=QUOTAS,
        scoping_only=True, question=f"Inspect the public RIB at {CORE}.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 4 and replay.calls == [(CORE, RIB)]
    assert result.termination["stop_code"] == "SCOPING_ONLY"
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        [original_capture] = tx.observations(result.case_id)
    rows = graph.route_observations(source_node)
    assert len(rows) == 4
    assert [row for row in rows if row.value.prefix != "0.0.0.0/0"] == original_rows
    [restored] = [edge for edge in graph.edges.values() if edge.source == source_node
                  and getattr(edge.target, "prefix", None) == "0.0.0.0/0"]
    assert restored.target.model_dump(mode="json", exclude_none=True) == omitted[0]
    [support] = restored.sources
    assert support.origin == "AGENT_PROPOSED"
    assert support.producer.tool_call_id == item_id
    assert {source_locator(ref) for ref in support.validation.locators} == {
        (original_capture.observation_id, CORE_RIB.stdout_digest, 243, 268),
        (original_capture.observation_id, CORE_RIB.stdout_digest, 425, 527),
    }
    [scan] = runtime.events(result, "scoping_assertion_archive_scanned")
    assert scan["observation_id"] == original_capture.observation_id
    assert scan["archive_scan_bytes"] == CORE_RIB.stdout_bytes
