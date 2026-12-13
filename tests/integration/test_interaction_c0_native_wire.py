"""Offline C0 checks: production Initial Scoping -> OpenAI SDK HTTP -> SQLite.

Run03's model replies and six HTTP capture envelopes are replayed without
reserialization of function arguments or access to real services. Additional
C/D reads use exact local capture text in an in-process replay envelope.
"""

import asyncio
import json
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from sqlite3 import connect
from stat import S_IMODE
from types import SimpleNamespace

import httpx
import openai
from dataclasses import replace

from native_tool_fixture import stored_material, canonical_values
import pytest

from anthill.workbench.projection import material_ranges
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.host.evidence_execution import EvidenceAccess
from anthill.host import history_authority
from anthill.host.scoping_budget import INITIAL_SCOPING_LIMITS
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.host.resources import BudgetResource
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observation_records import ObservationRecord
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.entrypoints.cli import main as cli_main
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive
from anthill.network.cli_topology import source_locator
from anthill.network.raw_outputs import RawOutputError, RawOutputStore

ROOT = Path(__file__).resolve().parents[2]
CAPTURES = ROOT / "CTBench_question" / "37"
RUN = ROOT / ".anthill/ctbench/ca-a-retest-2/run-03"
EXPERIMENT = ROOT / ".anthill/ctbench/scoping-history-tools-3x2"
PROVIDER = "https://api.deepseek.com"


def read_json(path):
    return json.loads(path.read_bytes())


def sdk(kind, round_no):
    return read_json(RUN / "sdk" / f"{round_no:04d}-{kind}.json")["body"]


def assistant(reply):
    return reply["choices"][0]["message"]


def named_calls(message):
    return [(row["id"], row["function"]) for row in message.get("tool_calls", ())]


def observations_proposed(reply):
    return [
        (args["device"].upper(), args["command"])
        for _, function in named_calls(assistant(reply))
        if function["name"] == "observe"
        for args in [json.loads(function["arguments"])]
    ]


def events(result, kind):
    return [event["payload"] for event in result.diagnosis_trace if event["kind"] == kind]


def tool_rows(messages):
    return {
        row["tool_call_id"]: json.loads(row["content"])
        for row in messages
        if row["role"] == "tool"
    }


def paired_batches(messages):
    """Validate ordered native pairing directly on actual serialized messages."""
    assert [row["role"] for row in messages[:2]] == ["system", "user"]
    assert messages[-1]["role"] == "user"
    history = iter(messages[2:-1])
    batches = []
    for row in history:
        assert row["role"] == "assistant", row
        pairs = named_calls(row)
        ids = [key for key, _ in pairs]
        assert len(set(ids)) == len(ids)
        feedback = []
        for key in ids:
            result = next(history)
            assert result["role"] == "tool" and result["tool_call_id"] == key
            feedback.append(json.loads(result["content"]))
        batches.append((row, feedback))
    return batches


class ArchiveReplay:
    """Read-only replay client restricted to frozen prefix or declared C/D calls."""

    def __init__(self, additional):
        self.names = {entry.name.upper(): entry for entry in CAPTURES.iterdir() if entry.is_dir()}
        historical_case = read_json(RUN / "run-03.json")["case_id"]
        # Fixture source, not a current Case: old graph payloads are never
        # opened or migrated by the v14 application.
        original = RUN / "state.sqlite3"
        archive = RawOutputStore(RUN / "state.sqlite3.raw_outputs", historical_case)
        self.envelopes = {}
        with connect(original.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (13,)
            for (payload,) in db.execute("SELECT payload FROM observations WHERE case_id = ?", (historical_case,)):
                row = ObservationRecord.model_validate_json(payload)
                metadata = row.payload["http_body_capture"]
                body = archive.read_capture(
                    metadata["digest"], metadata["captured_bytes"], account=lambda _: None,
                )
                assert sha256(body).hexdigest() == metadata["digest"]
                source_body = json.loads(body)
                self.envelopes[row.device, row.request.args["command"]] = (
                    source_body["device_name"], body,
                )
        assert len(self.envelopes) == 6
        self.additional = frozenset(additional)
        self.reads = []
        self.sent = {}

    async def request(self, path, payload=None):
        if path == "/ip/health":
            return HTTPReply(200, b'{"status":"ok"}')
        if path == "/ip/api/agent/get_devices_list":
            assert payload == {"question_id": 37}
            names = sorted(entry.name for entry in self.names.values())
            return HTTPReply(200, json.dumps({
                "status": "success", "question_id": 37, "devices": names, "device_count": len(names),
            }).encode())
        assert path == "/ip/api/agent/execute" and payload["question_number"] == 37
        device = payload["device_name"]
        command = payload["command"]
        key = device.upper(), command
        self.reads.append(key)
        if key in self.envelopes:
            actual_name, body = self.envelopes[key]
            assert actual_name == device
        else:
            assert key in self.additional, f"Unplanned physical read {key}"
            filename = command.replace(" | ", "___").replace(" ", "_") + ".txt"
            capture = (self.names[key[0]] / filename).read_text(encoding="utf-8")
            assert capture
            # This is a transport double, not a claim about Flask/runtime identity.
            # The content and CLI prompt convention come from the Q37 archive.
            body = json.dumps({
                "status": "success", "device_name": device, "command_executed": command,
                "result": f"<{device}> {command}\n{capture}",
            }).encode()
        self.sent[key] = body
        return HTTPReply(200, body)


@pytest.fixture
def fixture_case(monkeypatch):
    required = (
        CAPTURES / "platforms.json", RUN / "state.sqlite3", RUN / "public_question.json",
        RUN / "sdk" / "0007-response.json", EXPERIMENT / "R6-C-2" / "request.json",
    )
    missing = [path.relative_to(ROOT) for path in required if not path.is_file()]
    if missing:
        pytest.skip(f"Frozen offline Q37 fixtures unavailable: {missing}")
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return CTBenchCase.load(CAPTURES.parent / "q37_full_question_information.json")


def tool_reply(name, arguments, call_id):
    return {
        "id": f"completion-{call_id}", "object": "chat.completion", "created": 1,
        "model": "deepseek-flash",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments),
            }}],
        }}],
    }


def handoff_reply(wire, call_id="offline-handoff"):
    """Mock the current termination proposal; the recorded prefix remains untouched."""
    current = json.loads(wire["messages"][-1]["content"])
    ref = next(row["evidence_ref"] for row in material_ranges(current) if row.get("evidence_ref"))
    return tool_reply("handoff", {
        "handoff_readiness": "PARTIAL",
        "network_context": [{
            "statement": "Local readings provide an investigation starting point.",
            "epistemic_status": "OBSERVED", "source_refs": [ref],
        }],
        "unresolved_premises": [{
            "premise": "Ownership and end-to-end forwarding are not established.",
            "impact_on_diagnosis": "Do not infer an actual forwarding path.",
        }],
    }, call_id)


async def run_case(tmp_path, monkeypatch, fixture_case, choose, *, additional=(), scoping_only=True):
    from run_ctbench import _diagnose

    replay = ArchiveReplay(additional)
    environment = CTBenchEnvironment.from_captures(replay, 37, CAPTURES)
    store = SQLiteDomainStore(tmp_path / "case.sqlite3")
    original_sdk = openai.AsyncOpenAI
    original_delivered = EvidenceAccess.delivered
    received = []
    confirmed_feedback = defaultdict(list)
    errors = []

    def record_delivered(access, feedback, invocation):
        # confirm_working_set sends its own synthetic windows-only record.
        # It is not a tool feedback and receipts are asserted separately below.
        if isinstance(feedback, dict) and set(feedback) != {"windows"}:
            confirmed_feedback[invocation].append(deepcopy(feedback))
        return original_delivered(access, feedback, invocation)

    async def respond(request):
        try:
            assert str(request.url) == PROVIDER + "/chat/completions"
            assert request.method == "POST"
            raw = request.content
            wire = json.loads(raw)
            received.append((wire, sha256(raw).hexdigest()))
            body = choose(len(received), wire)
            if body is None:
                return httpx.Response(503, json={"error": {"message": "controlled offline failure"}})
            return httpx.Response(200, json=body)
        except Exception as exc:
            errors.append(exc)
            raise

    def client(**kwargs):
        assert "http_client" not in kwargs
        return original_sdk(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(EvidenceAccess, "delivered", record_delivered)
    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    frozen = read_json(RUN.parent / "plan" / "frozen.json")
    result = await _diagnose(
        SimpleNamespace(model="deepseek-flash"), fixture_case, store,
        {"OPENAI_API_KEY": "offline-c0-fixture", "OPENAI_BASE_URL": PROVIDER,
         "ANTHILL_DEEPSEEK_THINKING": "false"},
        environment, "case:ctbench-q37:c0-", scoping_only=scoping_only,
        quotas={BudgetResource(key): value for key, value in frozen["case_limits"].items()
                if key != "WALL_TIME_SECONDS"},
        wall_time_seconds=frozen["case_runner_effective_wall_ceiling"],
        # Preserve the finite C0 replay contract explicitly, not as a P3 default.
        scoping_limits=replace(INITIAL_SCOPING_LIMITS, max_reads=8, max_accesses=24),
    )
    if errors:
        raise errors[0]
    return result, store, replay, received, confirmed_feedback


def assert_business_facts(result, store, replay, expected_reads):
    assert replay.reads == expected_reads
    with store.transaction(write=False) as tx:
        rows = tx.observations(result.case_id)
        evidence = tx.evidence(result.case_id)
        topology = tx.topology(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == len(expected_reads)
        assert not budget.reservations
        assert [(row.device, row.request.args["command"]) for row in rows] == expected_reads
        assert all(row.status.value == "SUCCEEDED" and row.raw_archive_status == "AVAILABLE" for row in rows)
        assert {row.observation_id for row in rows} <= {entry.observation_id for entry in evidence}
        assert topology.nodes
        assert tx.diagnosis_events(result.case_id)
    archive = store.raw_outputs(result.case_id)
    for row in rows:
        original = replay.sent[row.device, row.request.args["command"]]
        [ref] = [record for record in row.raw_output_refs if record.stream == "stdout"]
        archived_stdout = archive.read_capture(ref.digest, ref.captured_bytes, account=lambda _: None)
        assert archived_stdout == json.loads(original)["result"].encode()
        assert row.payload["http_body_sha256"] == sha256(original).hexdigest()
    return rows


@pytest.mark.parametrize("scoping_only", [True, False], ids=["scoping-only", "normal-initial"])
async def test_run03_history_reaches_http_without_redelivery(tmp_path, monkeypatch, fixture_case, scoping_only):
    # Reproduce the archived return-only cut with its recorded progress threshold.
    def choose(round_no, wire):
        if round_no < 7:
            return sdk("response", round_no)
        if round_no == 7:
            return handoff_reply(wire, named_calls(assistant(sdk("response", round_no)))[0][0])
        assert not scoping_only
        assert round_no == 8 and wire["messages"][0]["content"].startswith("# General Diagnosis Agent")
        return tool_reply("respond", {
            "decision": "abstain", "summary": "Controlled stop after the frozen Scoping handoff.",
        }, "offline-gda-stop")

    result, store, replay, received, confirmed = await run_case(
        tmp_path, monkeypatch, fixture_case, choose, scoping_only=scoping_only,
    )
    assert len(received) == (7 if scoping_only else 8)
    if not scoping_only:
        assert [row["role"] for row in received[-1][0]["messages"]] == ["system", "user"]
        assert result.diagnostic_decision == "abstain"
    scope_wires = [wire for wire, _ in received[:7]]
    body_hashes = [body_hash for _, body_hash in received[:7]]
    all_batches = [paired_batches(wire["messages"]) for wire in scope_wires]
    assert all_batches[0] == []
    task_messages = [json.loads(wire["messages"][1]["content"]) for wire in scope_wires]
    assert all(task == task_messages[0] for task in task_messages)
    assert set(task_messages[0]) == {"mode", "scoping_goal", "original_user_task"}
    assert task_messages[0]["mode"] == "INITIAL_SCOPE"
    workbenches = [json.loads(wire["messages"][-1]["content"]) for wire in scope_wires]
    assert all("context_pack" in wb and "remaining_resources" in wb for wb in workbenches)
    assert all("recent_interactions" not in wb for wb in workbenches)

    for current, batch in enumerate(all_batches, 1):
        assert len(batch) == current - 1
        for origin, (projected, _) in enumerate(batch, 1):
            recorded = assistant(sdk("response", origin))
            assert projected.get("content") == recorded["content"]
            assert named_calls(projected) == named_calls(recorded)

    for cut, history_len in [(4, 9), (6, 15)]:
        actual = scope_wires[cut - 1]
        reference = read_json(EXPERIMENT / f"R{cut}-C-1" / "request.json")
        old = sdk("request", cut)
        assert [row["role"] for row in old["messages"]] == ["system", "user"]
        assert [row["role"] for row in actual["messages"]] == [row["role"] for row in reference["messages"]]
        # Keep provider controls and unchanged tools frozen across schema revisions.
        assert actual["messages"][0]["content"].startswith("# Scoping Agent")
        for key in ("model", "thinking", "temperature", "max_tokens"):
            assert actual[key] == reference[key]
        actual_tools = {t["function"]["name"]: t for t in actual["tools"]}
        reference_tools = {t["function"]["name"]: t for t in reference["tools"]}
        assert set(actual_tools) == set(reference_tools)
        if "structure_update" in actual_tools:
            assert "assertions" in actual_tools["structure_update"]["function"]["parameters"]["properties"]
        for tool_name in set(actual_tools) - {"structure_update", "handoff", "explore", "look", "observe"}:
            assert actual_tools[tool_name] == reference_tools[tool_name]
        old_results = tool_rows(reference["messages"])
        new_results = tool_rows(actual["messages"])
        assert len(new_results) == history_len
        assert list(old_results) == list(new_results)
        for key in old_results:
            new, old = new_results[key], old_results[key]
            assert new["status"] == old["status"]
            actual_feedback = new["evidence_access_feedback"]
            reference_feedback = old["evidence_access_feedback"]
            assert actual_feedback["operation"] == reference_feedback["operation"]
            assert actual_feedback["status"] == reference_feedback["status"]
            assert not actual_feedback.get("windows")
        wb = workbenches[cut - 1]
        assert len(material_ranges(wb)) == 6
        assert wb["remaining_resources"]["NETWORK_READ"] == 2
        assert {(window["device"], window["command"]) for window in material_ranges(wb)} == {
            item for rnd in (1, 3) for item in observations_proposed(sdk("response", rnd))
        }

    scope_calls = [event for event in events(result, "llm_started") if event["role"] == "diagnosis.scoping"]
    assert [event["sdk_body_sha256"] for event in scope_calls] == body_hashes
    for event, batches in zip(scope_calls, all_batches, strict=True):
        expected_feedback = (
            [row["evidence_access_feedback"] for row in batches[-1][1] if "evidence_access_feedback" in row]
            if batches else []
        )
        from anthill.workbench.projection import _present
        assert _present(confirmed.get(event["invocation"], []), set()) == canonical_values(stored_material(store, result.case_id), expected_feedback)
    delivery = events(result, "evidence_window_delivered")
    first_receipts = [event["receipt_id"] for event in delivery if event["invocation"] in {
        row["invocation"] for row in scope_calls
    }]
    assert len(first_receipts) == len(set(first_receipts)) == 6
    for index, first_bytes in [(1, 1678), (2, 0), (3, 224), (4, 0), (5, 0), (6, 0)]:
        invocation = scope_calls[index]["invocation"]
        [event] = [item for item in events(result, "evidence_working_set_confirmed")
                   if item["invocation"] == invocation]
        newly_delivered = [row for row in delivery if row["invocation"] == invocation]
        assert event["committed_first_delivery_bytes"] == event["new_confirmed_bytes"] == first_bytes
        assert sum(row["raw_bytes"] for row in newly_delivered) == first_bytes
    assert "termination" not in workbenches[-1]
    assert "observe" in {tool["function"]["name"] for tool in scope_wires[-1]["tools"]}
    expected_reads = [item for rnd in (1, 3) for item in observations_proposed(sdk("response", rnd))]
    assert_business_facts(result, store, replay, expected_reads)
    [handoff] = events(result, "scoping_result")
    assert handoff["physical_reads"] == 6 and handoff["handoff_mode"] == "AUTONOMOUS_RETURN"


@pytest.mark.parametrize("sample", [
    "R4-C-1", "R4-C-2", "R6-C-1", "R6-C-2",
    "R4-D-1", "R4-D-2", "R6-D-1", "R6-D-2",
])
async def test_frozen_nonseed_batch_uses_only_two_physical_reads(
    tmp_path, monkeypatch, fixture_case, sample,
):
    turn = int(sample[1])
    frozen = read_json(EXPERIMENT / sample / "response.json")
    requested = observations_proposed(frozen)

    def choose(round_no, wire):
        if round_no < turn:
            return sdk("response", round_no)
        if round_no == turn:
            current = json.loads(wire["messages"][-1]["content"])
            assert current["remaining_resources"]["NETWORK_READ"] == 2
            seeds = current["context_pack"]["authorized_investigation"]["seeds"]
            assert any(device not in seeds for device, _ in requested)
            if sample != "R4-D-2":
                assert all(device not in seeds for device, _ in requested)
            return frozen
        assert round_no == turn + 1
        return handoff_reply(wire)

    result, store, replay, received, _ = await run_case(
        tmp_path, monkeypatch, fixture_case, choose, additional=requested,
    )
    assert len(received) == turn + 1
    final = received[-1][0]["messages"]
    projected, feedback = paired_batches(final)[-1]
    assert named_calls(projected) == named_calls(assistant(frozen))
    read_feedback = [row for (_, call), row in zip(named_calls(projected), feedback, strict=True)
                     if call["name"] == "observe"]
    assert len(read_feedback) == len(requested)
    prefix = [item for rnd in (1, 3) for item in observations_proposed(sdk("response", rnd))]
    new_requested = [key for key in requested if key not in prefix]
    accepted = set(prefix + new_requested[:2])
    assert {key for key, row in zip(requested, read_feedback, strict=True)
            if row["status"].upper() == "EXECUTED"} == set(requested) & accepted
    assert all(row["status"].upper() in {"REJECTED", "SKIPPED"} and row["feedback"]
               for key, row in zip(requested, read_feedback, strict=True) if key not in accepted)
    rows = assert_business_facts(result, store, replay, prefix + new_requested[:2])
    by_read = {(row.device, row.request.args["command"]): row for row in rows}
    workbench = json.loads(final[-1]["content"])
    windows = {row["ref"] for row in material_ranges(workbench)}
    assert workbench["remaining_resources"]["NETWORK_READ"] == 0
    for key, returned in zip(requested, read_feedback, strict=True):
        if key in accepted:
            observation_id = by_read[key].observation_id
            assert stored_material(store, result.case_id)[returned["observation_id"]] == observation_id
            assert returned["observation_id"] in windows
    [handoff] = events(result, "scoping_result")
    assert handoff["physical_reads"] == 8
    assert [row.get("code") for row in events(result, "scoping_tool_result")
            if row["invocation"].endswith(f":{turn}") and row["status"] == "REJECTED"] == {
        "R4-C-1": ["SCOPING_NETWORK_READ_LIMIT"] * 2,
        "R4-C-2": ["SCOPING_NETWORK_READ_LIMIT"] * 2,
        "R6-C-1": ["SCOPING_NETWORK_READ_LIMIT"] * 2,
        "R6-C-2": ["INVALID_TOOL_ARGUMENTS"],  # Frozen obsolete graph envelope: Initial no longer accepts it.
    }.get(sample, [])
    if sample == "R4-D-2":
        [reused] = events(result, "scoping_read_reused")
        assert reused["physical_reads"] == 0
        assert reused["observation_id"] == by_read[requested[0]].observation_id
    assert handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
    if sample == "R6-C-1":
        # The former verifier-shared cap failed on the final handoff, record 33.
        [accepted_handoff] = [row for row in events(result, "scoping_interaction_tool_outcome")
                              if row["tool_call_id"] == "offline-handoff"]
        metadata = accepted_handoff["record"]
        assert accepted_handoff["round"] == 7 and metadata["status"] == "SAVED"
        record = tmp_path / "case.sqlite3.model_debug" / metadata["ref"]
        assert record.name == "0033.json"
        assert sha256(record.read_bytes()).hexdigest() == metadata["record_sha256"]
        assert json.loads(read_json(record)["payload"]["content"]) == {"status": "VALIDATED"}
        assert handoff["stop_reason"] == "SUBMITTED" and handoff["outcome"] == "PARTIAL"
        assert handoff["local_payload"]["network_context"][0]["statement"] == (
            "Local readings provide an investigation starting point."
        )
        assert result.termination["stop_code"] == "SCOPING_ONLY"

        opening_workbench = json.loads(received[0][0]["messages"][-1]["content"])
        starting_calls = opening_workbench["remaining_resources"]["LLM_CALL"]
        [count_audit] = [event["payload"] for event in result.diagnosis_trace
                         if "private_interaction_record_limit" in event["payload"]]
        assert count_audit["private_interaction_record_limit"] == 12 * starting_calls == 96
        calls = events(result, "llm_started")
        assert len(calls) == len(events(result, "model_response_acknowledged")) == 7
        assert [entry["sdk_body_sha256"] for entry in calls] == [digest for _, digest in received]
        first_receipts = events(result, "evidence_window_delivered")
        assert len({entry["receipt_id"] for entry in first_receipts}) == len(first_receipts) == 8
        assert [
            (len(entry["receipt_ids"]), entry["new_confirmed_bytes"], entry["committed_first_delivery_bytes"])
            for entry in events(result, "evidence_working_set_confirmed")
        ] == [(4, 1678, 1678), (4, 0, 0), (6, 224, 224),
              (6, 0, 0), (6, 0, 0), (8, 4153, 4153)]
        with store.transaction(write=False) as tx:
            _, budget = tx.budget(result.case_id, "VERIFICATION")
            assert budget.used == {
                BudgetResource.ARCHIVE_SCAN_BYTES: 54158, BudgetResource.EVIDENCE_ACCESS: 17,
                BudgetResource.LLM_CALL: 7, BudgetResource.MODEL_RAW_BYTES: 6055,
                BudgetResource.NETWORK_READ: 8,
            }


async def test_committed_execution_survives_unconfirmed_followup(tmp_path, monkeypatch, fixture_case):
    def choose(round_no, _):
        return sdk("response", 1) if round_no == 1 else None

    result, store, replay, received, confirmed = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    assert len(received) >= 2
    initial = sdk("response", 1)
    call_ids = [key for key, _ in named_calls(assistant(initial))]
    for wire, _ in received[1:]:
        [pair] = paired_batches(wire["messages"])
        assert named_calls(pair[0]) == named_calls(assistant(initial))
        assert all(row["status"] == "executed" for row in pair[1])
    assert not confirmed
    assert not events(result, "evidence_window_delivered")
    assert not events(result, "evidence_working_set_confirmed")
    assert_business_facts(result, store, replay, observations_proposed(initial))
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
    actual = [entry["payload"] for entry in persisted if entry["kind"] == "scoping_tool_result"]
    assert [row["tool_call_id"] for row in actual] == call_ids
    assert [row["status"] for row in actual] == ["EXECUTED"] * len(call_ids)




async def test_trusted_response_is_privately_recorded_before_ack_failure(
    tmp_path, monkeypatch, fixture_case, capsys,
):
    original_confirm = EvidenceAccess.confirm_working_set
    canary = "ack-failure-public-response-canary-74f5"
    reply = deepcopy(sdk("response", 2))
    assistant(reply)["content"] = canary

    def fail_ack(access, invocation, windows, **kwargs):
        if invocation.endswith(":2"):
            assert windows
            raise ContractViolation("C0_TEST_ACK_FAILURE")
        return original_confirm(access, invocation, windows, **kwargs)

    def choose(round_no, _):
        assert round_no in {1, 2}
        return sdk("response", 1) if round_no == 1 else reply

    monkeypatch.setattr(EvidenceAccess, "confirm_working_set", fail_ack)
    result, store, replay, received, _ = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    assert len(received) == 2
    assert not events(result, "evidence_window_delivered")
    assert not events(result, "evidence_working_set_confirmed")
    assert_business_facts(result, store, replay, observations_proposed(sdk("response", 1)))
    prior, received_event = events(result, "scoping_interaction_assistant_received")
    metadata = received_event["record"]
    assert metadata["status"] == "SAVED" and prior["invocation"] != received_event["invocation"]
    private_file = tmp_path / "case.sqlite3.model_debug" / metadata["ref"]
    assert S_IMODE(private_file.stat().st_mode) == 0o600
    assert S_IMODE(private_file.parent.stat().st_mode) == 0o700
    assert sha256(private_file.read_bytes()).hexdigest() == metadata["record_sha256"]
    original = read_json(private_file)["payload"]
    assert original["content"] == canary
    assert named_calls(original) == named_calls(assistant(reply))
    # Round 2 was received, but none of its proposals were admitted or persisted as effects.
    unexecuted = {key for key, _ in named_calls(assistant(reply))}
    assert not unexecuted & {row["tool_call_id"] for row in events(result, "scoping_tool_result")}
    assert not unexecuted & {row["tool_call_id"] for row in events(result, "scoping_interaction_tool_outcome")}
    snapshot = recover_diagnosis_trace(store, result.case_id)
    assert canary not in json.dumps(snapshot)
    assert await asyncio.to_thread(cli_main, [
        "resume", "--diagnosis", "--case-id", result.case_id,
        "--state-db", str(tmp_path / "case.sqlite3"),
    ]) == 0
    output = capsys.readouterr().out
    assert canary not in output
    assert json.loads(output) == snapshot


@pytest.mark.parametrize("scoping_only", [True, False], ids=["scoping-only", "normal-initial"])
async def test_missing_core_tool_archive_stops_after_committed_read(
    tmp_path, monkeypatch, fixture_case, scoping_only,
):
    real_save = LocalModelDebugArchive.write_scoping_interaction

    def refuse_tool_archive(archive, kind, binding, payload):
        if kind == "tool_outcome":
            raise OSError("injected archive write failure")
        return real_save(archive, kind, binding, payload)

    def choose(round_no, _):
        assert round_no == 1
        return sdk("response", 1)

    monkeypatch.setattr(LocalModelDebugArchive, "write_scoping_interaction", refuse_tool_archive)
    result, store, replay, received, confirmed = await run_case(
        tmp_path, monkeypatch, fixture_case, choose, scoping_only=scoping_only,
    )
    assert len(received) == 1 and not confirmed
    assert [event["role"] for event in events(result, "llm_started")] == ["diagnosis.scoping"]
    first = observations_proposed(sdk("response", 1))[:1]
    assert_business_facts(result, store, replay, first)
    assert not events(result, "evidence_window_delivered")
    [outcome] = events(result, "scoping_interaction_tool_outcome")
    assert outcome["tool_call_id"] == named_calls(assistant(sdk("response", 1)))[0][0]
    assert outcome["record"] == {"status": "UNAVAILABLE"}
    assert result.termination["stop_code"] == "SCOPING_INTERACTION_RECORD_FAILED"
    [handoff] = events(result, "scoping_result")
    assert handoff["handoff_mode"] == "HOST_FORCED_STOP"
    assert handoff["stop_reason"] == "SCOPING_INTERACTION_RECORD_FAILED"
    assert "injected archive write failure" not in json.dumps(result.diagnosis_trace)


async def test_revoked_historical_archive_prevents_next_http_send(
    tmp_path, monkeypatch, fixture_case,
):
    original_confirm = EvidenceAccess.confirm_working_set
    invalidated = []

    def invalidate_after_confirm(access, invocation, windows, **kwargs):
        granted = original_confirm(access, invocation, windows, **kwargs)
        if invocation.endswith(":3"):
            assert windows
            target = "ev:" + windows[0]["observation_id"] + ":raw-cli"
            with access.store.transaction() as tx:
                tx.mark_evidence_invalid(access.case().case_id, target, "controlled C0 source revocation")
            invalidated.append(target)
        return granted

    def choose(round_no, _):
        assert round_no in {1, 2, 3}
        return sdk("response", round_no)

    monkeypatch.setattr(EvidenceAccess, "confirm_working_set", invalidate_after_confirm)
    result, store, replay, received, _ = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    assert invalidated and len(received) == 3
    with store.transaction(write=False) as tx:
        assert tx.invalidations(result.case_id, invalidated[0])
        assert tx.observations(result.case_id)
    [stop] = events(result, "scoping_interaction_stopped")
    assert stop["stage"] == "HOST_DISPATCH"
    assert stop["code"] == "SCOPING_HISTORY_SOURCE_UNAUTHORIZED"
    assert not stop["assistant_received"]


async def test_corrupted_topology_capture_blocks_historical_disclosure(
    tmp_path, monkeypatch, fixture_case,
):
    """A same-size capture replacement defeats a locator-only, but not a source check."""
    original_confirm = EvidenceAccess.confirm_working_set
    disclosed_nodes = set()
    affected = []

    def choose(round_no, wire):
        assert round_no in {1, 2}
        if round_no == 2:
            payload = json.loads(wire["messages"][-1]["content"])
            disclosed_nodes.update(
                row["id"] for row in payload["context_pack"]["topology"]["nodes"]
                if row.get("attributes")
            )
        return sdk("response", round_no)

    def replace_after_confirm(access, invocation, windows, **kwargs):
        granted = original_confirm(access, invocation, windows, **kwargs)
        if not invocation.endswith(":2"):
            return granted
        case_id = access.case().case_id
        assert access.relations is not None
        node_id, source_ref, (observation_id, digest, start, stop) = next(
            (node.id, source_ref, locator)
            for node in access.relations().nodes
            if node.id in disclosed_nodes
            for sources in node.attribute_sources.values()
            for source in sources
            for source_ref in source.refs
            if (locator := source_locator(source_ref)) is not None
        )
        assert access.topology_sources()(source_ref) == observation_id
        case_hash = sha256(case_id.encode()).hexdigest()
        blob = (
            tmp_path / "case.sqlite3.raw_outputs" / case_hash / "sha256" / digest[:2] / digest
        )
        original = blob.read_bytes()
        assert 0 <= start < stop <= len(original)
        assert sha256(original).hexdigest() == digest
        # Only touch the test run's own archive, never the frozen source fixture.
        damaged = original[:start] + bytes([original[start] ^ 1]) + original[start + 1:]
        blob.write_bytes(damaged)
        raw = access.store.raw_outputs(case_id)
        raw.assert_archived(digest, len(original))
        with pytest.raises(RawOutputError, match="RAW_OUTPUT_DIGEST_MISMATCH"):
            raw.read_capture(digest, len(original), account=lambda _: None)
        affected.append((node_id, observation_id))
        return granted

    monkeypatch.setattr(EvidenceAccess, "confirm_working_set", replace_after_confirm)
    result, store, replay, received, _ = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    [(node_id, observation_id)] = affected
    assert node_id in disclosed_nodes
    assert len(received) == 2
    assert replay.reads == observations_proposed(sdk("response", 1))
    with store.transaction(write=False) as tx:
        assert tx.observation(result.case_id, observation_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == 2
    [stopped] = events(result, "scoping_interaction_stopped")
    assert stopped["stage"] == "HOST_DISPATCH"
    assert stopped["code"] == "SCOPING_HISTORY_SOURCE_UNAUTHORIZED"
    assert not stopped["assistant_received"]


async def test_live_initial_raw_policy_revocation_blocks_historical_disclosure(
    tmp_path, monkeypatch, fixture_case,
):
    original_bind = history_authority.bind_initial_history
    original_confirm = EvidenceAccess.confirm_working_set
    initial_pass = []
    disclosed = []

    def remember_pass(session, messages, **scope):
        if not initial_pass:
            initial_pass.append((session, scope["access"], scope["skill_state"], scope["check_context"]))
        else:
            [(bound_session, bound_access, skills, check)] = initial_pass
            assert session is bound_session and scope["access"] is bound_access
            assert scope["skill_state"] is skills and scope["check_context"] is check
        return original_bind(session, messages, **scope)

    def choose(round_no, wire):
        assert round_no in {1, 2}
        if round_no == 2:
            workbench = json.loads(wire["messages"][-1]["content"])
            assert workbench["context_pack"]["topology"]["nodes"]
            window = material_ranges(workbench)[0]
            disclosed.append((window["ref"], window["stream"], window["text"]))
        return sdk("response", round_no)

    def revoke_after_confirm(access, invocation, windows, **kwargs):
        granted = original_confirm(access, invocation, windows, **kwargs)
        if invocation.endswith(":2"):
            [(observation_id, stream, text)] = disclosed
            observation_id = stored_material(access.store, access.case().case_id)[observation_id]
            assert any(
                (row["observation_id"], row["stream"], row["text"])
                == (observation_id, stream, text)
                for row in windows
            )
            [(session, bound_access, _, _)] = initial_pass
            assert bound_access is access and access.allow_text
            # Update the actual live role policy, not the history validator.
            assert session.allow_model_raw_output
            session.allow_model_raw_output = False
        return granted

    monkeypatch.setattr(history_authority, "bind_initial_history", remember_pass)
    monkeypatch.setattr(EvidenceAccess, "confirm_working_set", revoke_after_confirm)
    result, store, replay, received, _ = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    [(observation_id, stream, text)] = disclosed
    observation_id = stored_material(store, result.case_id)[observation_id]
    assert len(received) == 2
    expected_reads = observations_proposed(sdk("response", 1))
    rows = assert_business_facts(result, store, replay, expected_reads)
    [row] = [row for row in rows if row.observation_id == observation_id]
    [locator] = [locator for locator in row.raw_output_refs if locator.stream == stream]
    assert locator.digest == sha256(text.encode()).hexdigest()
    with store.transaction(write=False) as tx:
        assert not tx.invalidations(result.case_id, "ev:" + observation_id + ":raw-cli")
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == 2
    [handoff] = events(result, "scoping_result")
    assert handoff["handoff_mode"] == "HOST_FORCED_STOP"
    assert handoff["stop_reason"] == "MODEL_WIRE_RAW_POLICY_CHANGED"



async def test_final_wire_record_failure_never_sends_or_charges_attempt(
    tmp_path, monkeypatch, fixture_case,
):
    real_save = LocalModelDebugArchive.write_scoping_interaction

    def refuse_wire_archive(archive, kind, binding, payload):
        if kind == "tools_sent":
            raise OSError("injected final wire record failure")
        return real_save(archive, kind, binding, payload)

    def choose(round_no, _):
        assert round_no == 1
        return sdk("response", 1)

    monkeypatch.setattr(LocalModelDebugArchive, "write_scoping_interaction", refuse_wire_archive)
    result, store, replay, received, confirmed = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    assert len(received) == 1 and not confirmed
    assert not events(result, "evidence_window_delivered")
    assert not events(result, "evidence_working_set_confirmed")
    assert_business_facts(result, store, replay, observations_proposed(sdk("response", 1)))
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == 1
        assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    [record] = events(result, "scoping_interaction_tools_sent")
    assert record["record"]["status"] == "UNAVAILABLE"
    assert result.termination["stop_code"] == "SCOPING_INTERACTION_RECORD_FAILED"


async def test_cross_batch_reused_provider_id_preserves_original_identity(
    tmp_path, monkeypatch, fixture_case,
):
    earlier = sdk("response", 1)
    later = deepcopy(sdk("response", 2))
    duplicate_id = named_calls(assistant(earlier))[0][0]
    assistant(later)["tool_calls"][0]["id"] = duplicate_id

    def choose(round_no, wire):
        assert round_no in {1, 2, 3}
        return (earlier, later)[round_no - 1] if round_no < 3 else handoff_reply(wire)

    result, store, replay, received, confirmed = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    assert len(received) == 3
    [prior, current] = paired_batches(received[-1][0]["messages"])
    assert named_calls(prior[0]) == named_calls(assistant(earlier))
    assert named_calls(current[0]) == named_calls(assistant(later))
    assert prior[1][0]["evidence_access_feedback"]["operation"] == "restore"
    assert current[1][0]["evidence_access_feedback"]["operation"] == "query_topology"
    third_attempt = events(result, "llm_started")[-1]
    from anthill.workbench.projection import _present
    assert _present(confirmed[third_attempt["invocation"]], set()) == [
        canonical_values(stored_material(store, result.case_id), row["evidence_access_feedback"]) for row in current[1]
    ]
    [first, second] = [row for row in events(result, "scoping_interaction_tool_outcome")
                       if row["tool_call_id"] == duplicate_id]
    assert first["invocation"] != second["invocation"]
    assert all(row["record"]["status"] == "SAVED" for row in (first, second))
    assert_business_facts(result, store, replay, observations_proposed(earlier))


async def test_private_record_count_overflow_stops_after_committed_read(
    tmp_path, monkeypatch, fixture_case,
):
    from anthill.host import scoping_budget

    # Keep the real writer and persistence, but make its test-only bound
    # small enough for the first actual post-commit tool outcome to overflow.
    monkeypatch.setattr(scoping_budget, "scoping_archive_record_limit", lambda _: 1)
    first_reply = sdk("response", 1)

    def choose(round_no, _):
        assert round_no == 1
        return first_reply

    result, store, replay, received, confirmed = await run_case(tmp_path, monkeypatch, fixture_case, choose)
    assert len(received) == 1 and not confirmed
    assert not events(result, "evidence_window_delivered")
    assert not events(result, "evidence_working_set_confirmed")
    assert_business_facts(result, store, replay, observations_proposed(first_reply)[:1])
    [response_record] = events(result, "scoping_interaction_assistant_received")
    assert response_record["record"]["status"] == "SAVED"
    assert Path(response_record["record"]["ref"]).name == "0001.json"
    [overflow] = events(result, "scoping_interaction_tool_outcome")
    assert overflow["tool_call_id"] == named_calls(assistant(first_reply))[0][0]
    assert overflow["record"] == {"status": "RUN_LIMIT"}
    assert result.termination["stop_code"] == "SCOPING_INTERACTION_RECORD_FAILED"
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == 1
        assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
