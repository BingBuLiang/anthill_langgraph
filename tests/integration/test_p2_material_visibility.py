"""A capture or projected first window is not a receipt until the SDK confirms delivery."""

import json
from collections import Counter

import pytest
from test_runtime_evaluation import CASE, WAIT, diagnose, stored_pin

from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.history import material_delivered
from anthill.host.policy import HostPolicy
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import READ_CLI

MARKER = "The local sample contains 41 records."
COMMAND = "display interface brief"
READ = ("read_cli", {"device": "EXAMPLE", "command": COMMAND, "purpose": "Inspect local state."})
READ_POLICY = HostPolicy(
    readable_devices=frozenset({"EXAMPLE"}), allowed_operations=frozenset({READ_CLI}),
)


class Replay:
    def __init__(self):
        self.reads = 0

    def environment(self):
        return CTBenchEnvironment(self, 98, {"EXAMPLE": (COMMAND,)})

    async def request(self, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            body = {"status": "success", "question_id": 98, "devices": ["EXAMPLE"],
                    "device_count": 1}
        else:
            assert (payload["device_name"], payload["command"]) == ("EXAMPLE", COMMAND)
            self.reads += 1
            body = {"status": "success", "device_name": "EXAMPLE", "command_executed": COMMAND,
                    "result": MARKER + "\n"}
        return HTTPReply(200, json.dumps(body).encode())


@pytest.mark.parametrize("allow_raw", (False, True))
async def test_archive_locator_differs_from_authorized_restored_material(
    tmp_path, monkeypatch, allow_raw,
):
    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "visibility.db")
    counts = Counter()
    refs = []
    calls = []

    def respond(ctx):
        actor = ctx["instance_handle"]
        counts[actor] += 1
        stage = counts[actor]
        if stage == 1:
            return [READ]
        if stage == 2:
            first = ctx["projection"]["feedback"][0]["result"]
            assert json.dumps(calls[-1]).count(MARKER) == int(allow_raw)
            if allow_raw:
                assert "raw_delivery" not in first and first["text"] == MARKER + "\n"
                assert "material_ref" not in first
                pin = f"window:{first['observation_id']}:0:{len(first['text'].encode())}"
                assert pin.startswith("window:") and pin in ctx["projection"]["material_refs"]
                refs.append(pin)
            else:
                assert "material_ref" not in first
            with store.transaction(write=False) as tx:
                [observation] = tx.observations(CASE)
                assert observation.raw_output_refs and observation.observation_id == first["observation_id"]
                assert not material_delivered(tx, CASE, actor).intersection(refs)
            return [("read_observation", {
                "purpose": "Verify output.",
                "observation": observation.observation_id, "byte_range": [0, len((MARKER + "\n").encode())],
            })]
        if stage == 3:
            [feedback] = ctx["projection"]["feedback"]
            if allow_raw:
                result = feedback["result"]
                assert result["status"] == "OK" and result["text"] == MARKER + "\n"
                assert result["material_ref"] == refs[0]
                assert json.dumps(calls[-1]).count(MARKER) == 2
                return [("query_topology", {"purpose": "Check links."})]
            else:
                assert feedback["outcome"] == "REJECTED"
                assert feedback["reason_code"] == "ARCHIVE_TEXT_DISABLED"
                assert MARKER not in json.dumps(calls)
        if stage == 4 and allow_raw:
            assert MARKER not in json.dumps(calls[-1])
            past = json.loads(calls[-1]["messages"][2]["content"])["result"]
            return [("read_observation", {**past["restore"], "purpose": "Verify output."})]
        if stage == 5 and allow_raw:
            restored = ctx["projection"]["feedback"][0]["result"]
            assert restored["material_ref"] == refs[0] and restored["text"] == MARKER + "\n"
            assert json.dumps(calls[-1]).count(MARKER) == 1
        return [WAIT]

    _, wires = await diagnose(
        store, monkeypatch, respond, environment=replay.environment(),
        host_policy=READ_POLICY,
        allow_model_raw_output=allow_raw, submitted=calls,
        provider_options={"provider_input_token_count": lambda messages, tools:
                          8192 if len(calls) == 3 and MARKER in str(messages) else 100},
    )
    assert len(calls) >= (5 if allow_raw else 3) and replay.reads == 1 and bool(refs) == allow_raw
    actor = wires[0]["instance_handle"]
    with store.transaction(write=False) as tx:
        assert {ref for ref in material_delivered(tx, CASE, actor) if ref.startswith("window:")} == set(refs)
        assert not tx.spans(CASE)
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.NETWORK_READ] == 1 and not ledger.reservations
        size = len((MARKER + "\n").encode()) if allow_raw else 0
        assert ledger.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == size
        assert ledger.used.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0) == size


async def test_case_preserves_native_history_and_scoped_delivery(tmp_path, monkeypatch):
    from test_runtime_evaluation import CANDIDATE, GDA, HVA, feedback_from_wire
    from test_runtime_p2a import ABSTAIN, finish

    from anthill.case.records import CaseStatus
    from anthill.entrypoints.application import VerificationCaseApplication

    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "native.db")
    calls, turns, pins = [], Counter(), []
    scoping = "diagnosis.scoping"

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        wire_input = json.loads(calls[-1]["messages"][-1]["content"])
        assert all("result" not in row for row in wire_input["projection"]["feedback"])
        feedback = feedback_from_wire(wire_input, calls[-1])
        menu = {t["function"]["name"] for t in calls[-1]["tools"]}
        assert "list_commands" in menu
        assert ("finish_diagnosis" in menu) == (role == GDA)
        assert ("cognition" in ctx["projection"]) == (role in {GDA, HVA})
        if role == HVA:
            if n == 1:
                assert pins[0] in ctx["projection"]["material_refs"]
                return [("record_claims", {"claims": [{
                    "statement": "Report available.", "sources": [pins[0]],
                }]})]
            [claim] = feedback[0]["result"]["claims"]
            return [("report", {"request_id": ctx["inbound"][0], "references": [claim],
                                "coverage": "PARTIAL", "verdict": "SUPPORTED",
                                "reason": "Confirmed only that the report is available."}), WAIT]
        if role == scoping:
            assert MARKER not in json.dumps(calls[-1])
            if n == 1:
                request = ctx["events"][0]["message"]
                assert request["references"] == [pins[1]]
                return [("recall_context", {"purpose": "Recheck prior findings.", "ref": pins[1]})]
            assert feedback[0]["result"]["cognition_graph"]["nodes"][0]["statement"] == "Report available."
            assert pins[0] not in ctx["projection"]["material_refs"]
            return [("inform", {"receiver": GDA, "note": "Only a claim was delivered."}), WAIT]
        assert role == GDA
        if n == 1:
            return [READ]
        if n == 2:
            assert [m["role"] for m in calls[-1]["messages"]] == ["system", "assistant", "tool", "user"]
            first = feedback[0]["result"]
            assert "raw_delivery" not in first and first["text"] == MARKER + "\n"
            size = len(first["text"].encode())
            pins.append(f"window:{first['observation_id']}:0:{size}")
            return [("read_observation", {
                "purpose": "Verify output.",
                "observation": first["observation_id"], "byte_range": [0, size],
            })]
        if n == 3:
            repeated = feedback[0]["result"]
            assert repeated["status"] == "OK" and repeated["text"] == MARKER + "\n"
            assert repeated["material_ref"] == pins[0] and json.dumps(calls[-1]).count(MARKER) == 2
            past = json.loads(calls[-1]["messages"][2]["content"])["result"]
            assert past["text"] == MARKER + "\n" and "restore" not in past
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})]
        if n == 4:
            pins[0] = feedback[0]["result"]["evidence_refs"][0]
            return [CANDIDATE]
        if n == 5:
            request = {"receiver": HVA, "hypothesis": "H1", "references": [pins[0]]}
            return [("request", request), WAIT]
        if n == 6:
            report = ctx["events"][0]["message"]
            assert report["primitive"] == "REPORT"
            pins.append(report["references"][0])
            notice = {"receiver": scoping, "note": "Check statement.", "references": [pins[1]]}
            return [("inform", notice), WAIT]
        if n == 7:
            assert ctx["events"][0]["message"]["note"] == "Only a claim was delivered."
            return [ABSTAIN]
        return [finish(feedback)]

    result, wires = await diagnose(
        store, monkeypatch, respond, submitted=calls, environment=replay.environment(),
        host_policy=READ_POLICY,  allow_model_raw_output=True,
    )
    assert result.status is CaseStatus.ABSTAINED and replay.reads == 1
    reopened = SQLiteDomainStore(store.path)
    application = VerificationCaseApplication(
        environment=replay.environment(), domain_store=reopened,
    )
    assert (await application.recover_diagnosis(CASE, execute=False))["execution_status"] == "ABSTAINED"
    with reopened.transaction(write=False) as tx:
        receiver = next(w["instance_handle"] for w in wires if w["capability"] == scoping)
        assert tx.observation(CASE, "O1").initiator == tx.execution(CASE)[0] != GDA
        assert stored_pin(store, pins[1]) in material_delivered(tx, CASE, receiver)
        assert pins[0] not in material_delivered(tx, CASE, receiver)
        assert len([e for e in tx.diagnosis_events(CASE) if e["kind"] == "delivery"]) >= 2


@pytest.mark.parametrize("catalog", [False, True])
async def test_catalog_hidden_without_backend_or_cli_permission(tmp_path, monkeypatch, catalog):
    menus = []
    options = {}
    if catalog:
        options = dict(environment=CTBenchEnvironment(Replay(), 98, {"EXAMPLE": ("show running-config bgpd",)}),
                       host_policy=HostPolicy(readable_devices={"EXAMPLE"}, allowed_operations={"READ_CLI"},
                                              allowed_config_sections=set()))
    await diagnose(SQLiteDomainStore(tmp_path / "menu.db"), monkeypatch, lambda ctx: [WAIT],
                   menus=menus, **options)
    assert menus and all("list_commands" not in menu for menu in menus)


async def test_partial_reply_and_out_of_catalog_read_are_not_disclosed(tmp_path, monkeypatch):
    class Interrupted(Replay):
        async def request(self, path, payload=None):
            if path.endswith("/execute"):
                assert payload["command"] == COMMAND
                self.reads += 1
                return HTTPReply(200, MARKER.encode(), error="TIMEOUT")
            return await super().request(path, payload)

    replay = Interrupted()
    store = SQLiteDomainStore(tmp_path / "partial.db")
    calls = []

    def respond(ctx):
        feedback = ctx["projection"]["feedback"]
        if len(calls) == 1:
            return [("read_cli", {**READ[1], "command": "display current-configuration"})]
        if len(calls) == 2:
            assert feedback[0]["outcome"] == "REJECTED"
            return [READ]
        if len(calls) == 3:
            with store.transaction(write=False) as tx:
                [obs] = tx.observations(CASE)
                [stream] = obs.raw_output_refs
                assert stream.stream == "stderr" and not stream.capture_complete
                return [("read_observation", {"purpose": "Verify output.", "observation": obs.observation_id})]
        if len(calls) == 4:
            assert feedback[0]["name"] == "read_observation"
            assert feedback[0]["outcome"] == "REJECTED"
            assert feedback[0]["reason_code"] == "ARCHIVE_SOURCE_UNAVAILABLE"
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=calls, environment=replay.environment(),
                   host_policy=READ_POLICY,  allow_model_raw_output=True)
    assert len(calls) >= 4 and replay.reads == 1
    assert MARKER not in json.dumps(calls)
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE)
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0 and not ledger.reservations


async def test_interface_only_catalog_limits_read_and_restore(tmp_path, monkeypatch):
    scoped = "display current-configuration interface Vlanif20"
    local = "interface Vlanif20\n description customer-20\n#\nreturn"
    outside = "private-other-interface-51"

    class Local(Replay):
        async def request(self, path, payload=None):
            if not path.endswith("/execute"):
                return await super().request(path, payload)
            self.reads += 1
            command = payload["command"]
            return HTTPReply(200, json.dumps({
                "status": "success", "device_name": "EXAMPLE", "command_executed": command,
                "result": local if command == scoped else local + outside,
            }).encode())

    client = Local()
    store = SQLiteDomainStore(tmp_path / "scoped.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            return [("list_commands", {"device": "EXAMPLE"})]
        [event] = ctx["projection"]["feedback"]
        if len(wires) == 2:
            assert event["result"]["commands"] == [scoped]
            return [("read_cli", {**READ[1], "command": "display current-configuration"})]
        if len(wires) == 3:
            assert event["outcome"] == "REJECTED" and not client.reads
            return [("read_cli", {**READ[1], "command": scoped})]
        if len(wires) == 4:
            assert event["result"]["text"] == local
            assert "material_ref" not in event["result"]
            pin = f"window:{event['result']['observation_id']}:0:{len(local.encode())}"
            assert pin in ctx["projection"]["material_refs"]
            return [("read_observation", {
                "purpose": "Verify output.",
                "observation": event["result"]["observation_id"], "byte_range": [0, len(local.encode())],
            })]
        if len(wires) == 5:
            repeated = event["result"]
            assert repeated["status"] == "OK" and repeated["text"] == local
            assert repeated["material_ref"] in ctx["projection"]["material_refs"]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires,
                   environment=CTBenchEnvironment(client, 98, {"EXAMPLE": (scoped,)}),
                   host_policy=READ_POLICY,  allow_model_raw_output=True)
    assert len(wires) >= 5 and client.reads == 1 and outside not in json.dumps(wires)
    with store.transaction(write=False) as tx:
        [obs] = tx.observations(CASE)
        assert obs.request.command == scoped
        assert outside not in str(tx.spans(CASE,limit=-1))


async def test_shared_basis_remains_valid_after_first_personal_inspection(tmp_path, monkeypatch):
    from test_runtime_evaluation import GDA, feedback_from_wire
    from test_structural_assertions_k4 import interface, record_nodes

    from anthill.case.records import CaseStatus

    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "handoff.db")
    calls, turns, source = [], Counter(), {}
    scoping = "diagnosis.scoping"

    def draft():
        return "save_diagnosis", {
            "kind": "PARTIAL", "summary": "The fixture reports 41 records.",
            "sources": [source["material_ref"]], "unresolved": ["The cause remains unknown."],
        }

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = feedback_from_wire(ctx, calls[-1])
        if role == scoping:
            if n == 1:
                return [READ]
            if n == 2:
                return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})]
            if n == 3:
                source["material_ref"] = feedback[0]["result"]["evidence_refs"][0]
                return [record_nodes([source["material_ref"]], interface("N"))]
            return [("handoff", {"receiver": GDA, "references": ["N"]})]
        assert role == GDA
        if n == 1:
            [index] = ctx["projection"]["evidence_index"]
            assert index["version_ref"] == source["material_ref"]
            assert index["consumption"] == "INDEX_ONLY" and not index["referenceable"]
            assert MARKER not in json.dumps(calls[-1])
            assert ctx["owner"] == ctx["instance_handle"]
            return [draft()]
        if n == 2:
            assert feedback[0]["outcome"] == "REJECTED"
            assert feedback[0]["reason_code"] == "EVIDENCE_CONTENT_REQUIRED"
            with store.transaction(write=False) as tx:
                assert not tx.saved_result(CASE, "R1")
                assert source["material_ref"] not in material_delivered(tx, CASE, ctx["instance_handle"])
            return [("inspect_evidence", {"ref": source["material_ref"]})]
        if n == 3:
            assert MARKER in json.dumps(calls[-1])
            return [draft(), draft()]
        assert n == 4 and [row["result"] for row in feedback] == ["R1", "R1"]
        with store.transaction(write=False) as tx:
            assert tx.saved_result(CASE, "R1")["actor"] == ctx["instance_handle"]
            assert not tx.saved_result(CASE, "R2")
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, _ = await diagnose(
        store, monkeypatch, respond, root=scoping, submitted=calls,
        environment=replay.environment(), host_policy=READ_POLICY,
         allow_model_raw_output=True,
    )
    assert result.status == CaseStatus.COMPLETED and replay.reads == 1
    assert result.diagnosis_result.diagnostic_decision == "partial"


async def test_verifier_inform_wakes_waiting_owner_without_delivering_body(tmp_path, monkeypatch):
    from test_runtime_evaluation import CANDIDATE, FACT, GDA, HVA, RECORD_SAMPLE, append_observation

    store = SQLiteDomainStore(tmp_path / "inform.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == HVA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE]
            if n == 2:
                return [("inform", {"receiver": GDA, "references": [FACT]})]
            return [WAIT]
        assert role == GDA
        if n == 1:
            return [CANDIDATE]
        if n == 2:
            return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
        if n == 3:
            [event] = ctx["events"]
            assert event["message"]["primitive"] == "INFORM"
            assert event["source_only_refs"] == [FACT]
            assert FACT not in ctx["projection"]["material_refs"]
            return [("inspect_evidence", {"ref": FACT})]
        assert FACT in ctx["projection"]["material_refs"]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert turns[GDA] >= 4
