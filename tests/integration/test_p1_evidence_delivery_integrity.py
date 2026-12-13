"""P1 Evidence delivery through real Mock SDK, Host, archive, and SQLite transactions."""

from native_tool_fixture import scoping_handoff
from asyncio import CancelledError
import json

from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime_fixture
from gda_fixtures import sdk_feedback
from httpx import ReadTimeout, Response
from test_p2_material_visibility import OSPF, cli
from test_r1_multihop_integration import (
    SEED, TRANSIT, _checked_wire, _environment, _observe, _task_interpretation,
)
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.network.containerlab import Capture, DockerExecTransport


SHORT = "EDGE_LINK_UP: primary path ok.\n"
ABSTAIN = {"decision": "abstain", "summary": "The cause remains unresolved."}


def _require_no_receipt(tmp_path):
    store = SQLiteDomainStore(tmp_path / "p01.db", read_only=True)
    with store.transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        assert not any(event["kind"] == "evidence_window_delivered"
                       for event in tx.diagnosis_events(case_id))


def _matches_in_wire(value, literal):
    if isinstance(value, dict):
        return sum(_matches_in_wire(item, literal) for item in value.values())
    if isinstance(value, list):
        return sum(_matches_in_wire(item, literal) for item in value)
    if isinstance(value, str):
        if value.startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                pass
            else:
                return _matches_in_wire(decoded, literal)
        return value.count(literal)
    return 0


def _receiver_confirmations(store, result, observation_id):
    with store.transaction(write=False) as tx:
        return [
            row["payload"] for row in tx.diagnosis_events(result.case_id)
            if row["kind"] == "evidence_window_delivered"
            and row["payload"].get("observation_id") == observation_id
            and row["payload"]["actor"].startswith("diagnosis.general:")
        ]


def _check_raw_delivery(row, *, complete, shown, captured, status):
    assert row["tool"] == "observe"
    assert (raw := row["raw_delivery"])["stream"] == "stdout"
    assert raw["captured_bytes"] == captured
    assert raw["capture_complete"] is complete
    assert raw["truncated"] is (not complete)
    assert raw["ranges_in_this_request"] == ([[0, shown]] if shown else [])
    assert raw.get("undelivered_ranges", []) == ([[shown, captured]] if shown < captured else [])
    assert raw["status"] == status
    return raw


@pytest.mark.parametrize(
    ("retry_status", "turn_cap"),
    [(None, None), (503, None), (429, None), (None, 12)],
    ids=["normal", "http-503-exact-raw-quota", "http-429-exact-raw-quota", "display-cap-12"],
)
async def test_observe_presents_short_stdout_once_and_only_confirms_received_range(
    tmp_path, monkeypatch, retry_status, turn_cap,
):
    assert len(SHORT.encode()) == 31
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: SHORT}))
    if turn_cap is not None:
        monkeypatch.setitem(ROLE_RAW_TURN_BYTES, "general", turn_cap)
    attempts = []
    shown = turn_cap or 31

    def provider(messages, payload):
        attempts.append((messages, payload))
        if len(attempts) == 1:
            return tools_reply(*_observe(SEED))
        _require_no_receipt(tmp_path)  # No proactive / failed-attempt durable receipt.
        if retry_status is not None and len(attempts) == 2:
            return Response(retry_status, json={"error": {"message": "Fixture temporary rejection."}})
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=(SEED,), operations={READ_CLI},
        quotas={BudgetResource.MODEL_RAW_BYTES: 31}, verification_protection={},
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    assert len(attempts) == (3 if retry_status is not None else 2)
    [read] = events(result, "diagnosis_read")
    assert read["physical_reads"] == 1
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert budget.used[BudgetResource.MODEL_RAW_BYTES] == shown
    assert budget.used[BudgetResource.LLM_CALL] == len(events(result, "llm_started"))
    assert budget.used.get(BudgetResource.EVIDENCE_ACCESS, 0) == 0

    for messages, payload in attempts[1:]:
        [item] = sdk_feedback(messages).values()
        assert stored_material(store, result.case_id)[item["observation_id"]] == observation.observation_id
        assert item["executed"] is True
        assert item["execution_status"] == "SUCCEEDED"
        [window] = material_ranges(payload)
        assert stored_material(store, result.case_id)[window["ref"]] == observation.observation_id
        assert window["text"] == SHORT[:shown]
        assert (window["start_byte"], window["end_byte"]) == (0, shown)
        assert _matches_in_wire(messages, SHORT[:shown]) == 1
        raw = _check_raw_delivery(item, complete=True, shown=shown, captured=31,
                                  status="OK" if turn_cap is None else "PARTIAL")
        assert raw["capture_ref"] == window["ref"]
        if turn_cap is not None:
            assert raw["code"] == "WORKING_SET_CAPACITY"
            assert raw["restore_available"] is True

    [confirmed] = _receiver_confirmations(store, result, observation.observation_id)
    assert (confirmed["start_byte"], confirmed["end_byte"]) == (0, shown)
    assert confirmed["new_coverage_bytes"] == shown
    following = [row for row in events(result, "llm_finished")
                 if row.get("invocation", "").startswith("diagnosis:1")]
    assert len(following) == (2 if retry_status is not None else 1)
    assert (following[-1]["outcome"], following[-1]["invocation"]) == ("RECEIVED", confirmed["invocation"])
    if retry_status is not None:
        assert following[0]["outcome"] != "RECEIVED"
        assert following[0]["invocation"] != confirmed["invocation"]


@pytest.mark.parametrize("fault", ["unknown-timeout", "untrusted-http-200", "receipt-write"])
async def test_unresolved_delivery_neither_donates_raw_lease_nor_admits_unconfirmed_basis(
    tmp_path, monkeypatch, fault,
):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: SHORT}))
    original_append = DomainTransaction.append_diagnosis_event
    attempts = []
    failed_receipts = []

    def append(tx, case_id, sequence, event):
        if (
            fault == "receipt-write" and event["kind"] == "evidence_window_delivered"
            and event["payload"]["actor"].startswith("diagnosis.general:")
        ):
            failed_receipts.append(event["payload"])
            raise OSError("Fixture GDA Receipt persistence failure.")
        return original_append(tx, case_id, sequence, event)

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", append)

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return _task_interpretation()
        attempts.append(wire)
        if len(attempts) == 1:
            return tools_reply(*_observe(SEED))
        if len(attempts) == 2:
            if fault == "unknown-timeout":
                raise ReadTimeout("Fixture transport delivery is unknown.", request=request)
            if fault == "untrusted-http-200":
                # Valid provider envelope, but it cannot confirm the dispatched request:
                # production requires the single returned choice to have index 0.
                return completion(choices=[{
                    "index": 1, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Untrusted fixture response."},
                }])
            payload = json.loads(wire["messages"][-1]["content"])
            [window] = material_ranges(payload)
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "A local link event may explain the service failure.",
                "rationale": "The return is a relevant observation only if its receipt commits.",
                "fault_targets": [SEED],
                "basis_refs": [window["evidence_ref"]],
            }]})
        return tools_reply("respond", ABSTAIN)

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=(SEED,), operations={READ_CLI},
        quotas={BudgetResource.MODEL_RAW_BYTES: 31}, verification_protection={},
    )
    [read] = events(result, "diagnosis_read")
    assert read["physical_reads"] == 1
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    pending = {key: quota[BudgetResource.MODEL_RAW_BYTES] for key, quota in budget.reservations.items()
               if quota.get(BudgetResource.MODEL_RAW_BYTES)}
    assert list(pending.values()) == [31]
    assert not _receiver_confirmations(store, result, observation.observation_id)
    assert not events(result, "cognition_committed")

    if fault == "receipt-write":
        assert len(attempts) == 2 and result.diagnostic_decision is None and len(failed_receipts) == 1
        assert result.status.value == "FAILED"
        assert "Fixture GDA Receipt persistence failure." in result.termination["reason"]
        assert any(row.get("invocation") == failed_receipts[0]["invocation"]
                   for row in events(result, "model_response_acknowledged"))
    else:
        assert len(attempts) == 3 and result.diagnostic_decision == "abstain"
        assert not any(row.get("invocation") == "diagnosis:1"
                       for row in events(result, "model_response_acknowledged"))
        if fault == "untrusted-http-200":
            [failed] = [row for row in events(result, "llm_finished") if row.get("invocation") == "diagnosis:1"]
            assert failed["code"] == "INCOMPLETE_MODEL_RESPONSE"
        assert _matches_in_wire(attempts[1]["messages"], SHORT) == 1
        assert _matches_in_wire(attempts[-1]["messages"], SHORT) == 0
        [row] = sdk_feedback(attempts[-1]["messages"]).values()
        assert stored_material(store, result.case_id)[row["observation_id"]] == observation.observation_id
        raw = _check_raw_delivery(row, complete=True, shown=0, captured=31, status="OMITTED")
        assert raw["code"] == "PREVIOUS_DELIVERY_UNCONFIRMED"
        assert raw["restore_available"] is False and raw["capture_ref"]


async def test_observe_does_not_turn_failed_truncated_capture_into_successful_partial_display(tmp_path, monkeypatch):
    capture = SHORT[:18].encode()

    async def execute(_self, _container, argv, **_kwargs):
        assert argv[-1] == OSPF
        return Capture(capture, b"", 0, "SUCCESS", truncated=True, stdout_truncated=True)

    monkeypatch.setattr(DockerExecTransport, "exec_read_only", execute)
    requests = []
    errors = []

    def provider(request):
        try:
            wire = json.loads(request.content)
            if "tools" not in wire:
                return completion(content=SCOPING)
            requests.append(wire)
            if len(requests) == 1:
                return tools_reply("observe", cli(OSPF))
            return tools_reply("respond", ABSTAIN)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider, operations={READ_CLI})
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    assert len(requests) == 2
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
    stdout = next(row for row in observation.raw_output_refs if row.stream == "stdout")
    assert stdout.truncated and not stdout.capture_complete and stdout.captured_bytes == len(capture)
    archive = store.raw_outputs(result.case_id)
    assert archive.read_range(stdout.digest, stdout.captured_bytes, 0, len(capture)).data == capture
    [item] = sdk_feedback(requests[-1]["messages"]).values()
    assert stored_material(store, result.case_id)[item["observation_id"]] == observation.observation_id
    assert item["executed"] is True and item["execution_status"] == "FAILED"
    assert item["code"] == "OUTPUT_TRUNCATED"
    assert "raw_delivery" not in item  # Opening a failed capture is not a successful observe delivery.
    payload = json.loads(requests[-1]["messages"][-1]["content"])
    assert not material_ranges(payload)
    assert not _receiver_confirmations(store, result, observation.observation_id)


async def test_each_observe_batch_item_retains_actual_result_and_current_coverage(tmp_path, monkeypatch):
    long_device, short_device = TRANSIT
    captures = {SEED: SHORT, long_device: "Long isolated system sample. " * 4,
                short_device: "Secondary path up.\n"}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    monkeypatch.setitem(ROLE_RAW_TURN_BYTES, "general", 40)
    gda = []

    def provider(messages, payload):
        gda.append((messages, payload))
        if len(gda) == 1:
            return tools_reply(*_observe(SEED))
        if len(gda) == 2:
            return tools_reply(
                *_observe(long_device), _observe(short_device), _observe(SEED), _observe("NO-SUCH-DEVICE"),
            )
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=tuple(captures), operations={READ_CLI},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    assert len(gda) == 3
    first = sdk_feedback(gda[1][0])["call-0"]
    messages, payload = gda[-1]
    outcomes = sdk_feedback(messages)
    assert set(outcomes) == {"call-0", "call-1", "call-2", "call-3"}
    assert outcomes["call-2"]["observation_id"] == first["observation_id"]
    assert outcomes["call-2"]["executed"] is False and outcomes["call-2"]["reused"] is True
    denied = outcomes["call-3"]
    assert denied["status"].upper() == "REJECTED" and denied["executed"] is False
    assert "raw_delivery" not in denied

    windows = material_ranges(payload)
    shown_bytes = sum(row["end_byte"] - row["start_byte"] for row in windows)
    assert shown_bytes <= 40
    with store.transaction(write=False) as tx:
        observations = {row.device: row for row in tx.observations(result.case_id)}
    assert set(observations) == set(captures)
    assert len(events(result, "diagnosis_read")) == 3
    assert len(events(result, "diagnosis_read_reused")) == 1
    assert result.termination["verification_budget_used"]["NETWORK_READ"] == 3

    for call, device in zip(("call-0", "call-1", "call-2"), (long_device, short_device, SEED), strict=True):
        row = outcomes[call]
        assert stored_material(store, result.case_id)[row["observation_id"]] == observations[device].observation_id
        assert row["execution_status"] == "SUCCEEDED"
        assert row["executed"] is (device != SEED)
        raw = row["raw_delivery"]
        actual = [[window["start_byte"], window["end_byte"]] for window in windows
                  if window["ref"] == row["observation_id"]]
        assert raw["ranges_in_this_request"] == actual
        assert raw["captured_bytes"] == len(captures[device].encode())
        if raw.get("undelivered_ranges"):
            assert raw["status"] in {"OMITTED", "PARTIAL"}
            assert raw["code"] and raw["restore_available"] and raw["capture_ref"]
        if device != SEED:
            confirmed = _receiver_confirmations(store, result, observations[device].observation_id)
            assert [[window["start_byte"], window["end_byte"]] for window in confirmed] == actual
    assert any(outcomes[call]["raw_delivery"]["status"] in {"OMITTED", "PARTIAL"} for call in ("call-0", "call-1"))


async def test_historical_scoping_limits_do_not_overwrite_current_gda_observation(tmp_path, monkeypatch):
    next_hop = TRANSIT[0]
    captures = {SEED: SHORT, next_hop: "Far next hop replies, adjacency UP.\n"}
    open_at_handoff = ("Far next hop was not observed.", "The uplink counters were not checked.")
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    scoping_turns = []
    gda = []

    def provider(messages, payload):
        if messages[0]["content"].startswith("# Scoping Agent"):
            scoping_turns.append(payload)
            if len(scoping_turns) == 1:
                return tools_reply(*_observe(SEED))
            return tools_reply("handoff", scoping_handoff(*(
                (premise, "Only the initial local edge had been inspected.") for premise in open_at_handoff
            )))
        gda.append((messages, payload))
        if len(gda) == 1:
            return tools_reply(*_observe(next_hop))
        return tools_reply("respond", {**ABSTAIN, "unresolved": [open_at_handoff[1]]})

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=tuple(captures), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=3, max_reads=2, case_reserve=()),
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    assert len(scoping_turns) == 2 and len(gda) == 2
    [historical] = events(result, "scoping_result")
    assert historical["outcome"] == "PARTIAL"
    [first, last] = [payload["context_pack"]["scoping_result"] for _, payload in gda]
    assert "delegation_id" not in first and "delegation_id" not in last
    [first_message, last_message] = [payload["context_pack"]["initial_handoff"] for _, payload in gda]
    assert first_message == last_message
    assert historical["communication_ref"] == first_message["message_id"]
    assert tuple(row["premise"] for row in first_message["payload"]["unresolved_premises"]) == open_at_handoff
    index = stored_material(store, result.case_id)
    assert first["observation_refs"] == last["observation_refs"]
    assert [index[r] for r in first["observation_refs"]] == historical["observation_refs"]
    with store.transaction(write=False) as tx:
        observations = {row.device: row for row in tx.observations(result.case_id)}
    assert observations[SEED].initiator == "diagnosis.scoping"
    assert observations[next_hop].initiator == "diagnosis.general"
    next_obs = observations[next_hop].observation_id
    assert next_obs not in historical["observation_refs"]
    current = next(row for row in material_ranges(gda[-1][1]) if index[row["ref"]] == next_obs)
    assert current["text"] == captures[next_hop]
    current_feedback = sdk_feedback(gda[-1][0])["call-0"]
    assert index[current_feedback["observation_id"]] == next_obs
    _check_raw_delivery(current_feedback, complete=True, shown=len(captures[next_hop].encode()),
                        captured=len(captures[next_hop].encode()), status="OK")
    assert result.diagnosis_result.proposal.unresolved == (open_at_handoff[1],)


async def test_cancel_after_actual_dispatch_keeps_unconfirmed_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: SHORT}))
    sent = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return _task_interpretation()
        sent.append(wire)
        if len(sent) == 1:
            return tools_reply(*_observe(SEED))
        assert len(sent) == 2
        payload = json.loads(wire["messages"][-1]["content"])
        [window] = material_ranges(payload)
        assert window["text"] == SHORT
        assert (window["start_byte"], window["end_byte"]) == (0, 31)
        raise CancelledError

    with pytest.raises(CancelledError):
        await run_case(
            tmp_path, monkeypatch, provider, devices=(SEED,), operations={READ_CLI},
            quotas={BudgetResource.MODEL_RAW_BYTES: 31}, verification_protection={},
        )
    with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
        [observation] = tx.observations("case:p01")
        _, budget = tx.budget("case:p01", "VERIFICATION")
        journal = tx.diagnosis_events("case:p01")
    assert len(sent) == 2
    assert observation.device == SEED
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    assert [q[BudgetResource.MODEL_RAW_BYTES] for q in budget.reservations.values()
            if q.get(BudgetResource.MODEL_RAW_BYTES)] == [31]
    assert not any(row["kind"] == "evidence_window_delivered" for row in journal)
    assert not any(row["kind"] == "cognition_committed" for row in journal)
    assert journal[-1]["payload"]["stop_code"] == "CANCELLED"
