"""Production Runtime + SDK + SQLite + a fully offline read adapter."""

import json
from datetime import UTC, datetime
from time import time

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.epochs import ContextEpochs
from anthill.host.resources import BudgetResource
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.host.executor import runtime_hooks, validate_runtime_input
from anthill.host.loop import run_case
from anthill.host.permissions import ReadPermissionPolicy
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.gateway import GatekeepingReadGateway

ROOT = "diagnosis.general"
CASE = "case:inert"


async def test_production_read_commits_authorized_evidence_and_actual_delivery(monkeypatch, tmp_path):
    store = SQLiteDomainStore(tmp_path / "state.db")
    epochs = ContextEpochs(config_epoch="cfg1", state_epoch="state1")
    case = CaseRecord(
        case_id=CASE,
        task=TaskContract(
            question="Check the document fixture EXAMPLE.",
            goal=DiagnosisGoal.single_symptom("Missing entry."),
            readable_devices=frozenset({"EXAMPLE"}),
            denied_read_devices=frozenset({"PRIVATE"}),
            allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
            scope_seeds=("EXAMPLE",),
        ),
    )
    with store.transaction() as tx:
        tx.create(case)
        tx.record(CASE, kind="initialized", **epochs.model_dump())

    fake = FakeReadGateway({
        ("EXAMPLE", READ_LLDP_NEIGHBORS): {
            "device": "EXAMPLE", "completeness": "COMPLETE", **epochs.model_dump(),
            "adjacencies": [{
                "local_device": "EXAMPLE", "local_interface": "first",
                "remote_device": "PAPER", "remote_interface": "second",
            }],
        },
    })
    roles = AgentRoleRegistry.from_package()
    capabilities = containerlab_capabilities()

    def gateway(current, observations, actor):
        return GatekeepingReadGateway(
            fake, case=current, capabilities=capabilities, observations=observations,
            permissions=ReadPermissionPolicy.for_task(current.task), initiator=actor,
        )

    hooks = runtime_hooks(
        roles=roles, read_gateway=gateway, capabilities=capabilities, epochs=epochs, store=store,
    )
    evidence_wire = []
    calls = 0

    async def mock(request):
        nonlocal calls
        calls += 1
        sdk = json.loads(request.content)
        ctx = json.loads(sdk["messages"][-1]["content"])
        if calls == 1:
            commands = [
                ("read_network_state", {"device": device, "operation": READ_LLDP_NEIGHBORS,
                                  "purpose": "Review the fixture."})
                for device in ("PRIVATE", "EXAMPLE")
            ]
        else:
            commands = [("wait", {})]
            evidence_wire.extend(ctx["workbench"]["evidence_summary"])
        return httpx.Response(200, json={
            "id": "completion", "created": 0, "model": "offline", "object": "chat.completion",
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": f"call-{i}", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(args),
                }} for i, (name, args) in enumerate(commands)],
            }}],
        })

    model = _production_mock(monkeypatch, mock, store, roles, hooks)
    result = await run_case(
        store, CASE, root=ROOT, roles=roles, invoke=model.invoke,
        limits={"deadline": time() + 10, "token_bound": 1000},
        quotas={BudgetResource.NETWORK_READ: 1, BudgetResource.LLM_CALL: 5,
                BudgetResource.LLM_TOKEN: 5000}, **hooks,
    )
    assert result["reason_code"] == "GLOBAL_QUIESCENCE"
    assert [request.device for request in fake.calls] == ["EXAMPLE"]
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        [observation] = tx.observations(CASE)
        [evidence] = tx.evidence(CASE)
        owner, _ = tx.execution(CASE)
        assert observation.initiator == owner
        assert evidence.observation_id == observation.observation_id
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1
        events = tx.diagnosis_events(CASE)
        reads = [event for event in events if event["kind"] == "action"
                 and event["name"] == "read_network_state"]
        assert [event["outcome"] for event in reads] == ["REJECTED", "EXECUTED"]
        assert reads[0]["reason_code"] == "POLICY_DENIED"
        assert reads[1]["result"]["observation_id"] == observation.observation_id
        shown = {row["version_ref"] for row in evidence_wire if row.get("version_ref")}
        assert len(shown) == 1
        assert shown <= {ref for event in events if event["kind"] == "material_delivered"
                         and event["actor"] == owner for ref in event["refs"]}


def _production_mock(monkeypatch, mock, store, roles, hooks):
    constructor = openai.AsyncOpenAI

    def mocked(*args, **kwargs):
        client = kwargs["http_client"]
        kwargs["http_client"] = httpx.AsyncClient(
            transport=httpx.MockTransport(mock), event_hooks=client.event_hooks, trust_env=False,
        )
        return constructor(*args, **kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", mocked)
    return OpenAIStructuredModel(
        DiagnosisTrace(case_id=CASE, store=store), api_key="fixture-key-not-on-wire",
        base_url="https://offline.invalid/v1", model="offline",
        roles=roles, context_limit_tokens=1000,
        validate_input=lambda wire: validate_runtime_input(
            store, CASE, wire, hooks["resolve"], hooks["authorize"], project=hooks["project"],
        ),
    )


@pytest.mark.parametrize("allow_raw", [True, False])
async def test_archive_restore_gate_and_confirmed_exact_span(monkeypatch, tmp_path, allow_raw):
    store = SQLiteDomainStore(tmp_path / "raw.db")
    case = CaseRecord(
        case_id=CASE,
        task=TaskContract(
            question="Review the sample text.",
            goal=DiagnosisGoal.single_symptom("Missing sample."),
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({"READ_DEVICE_CONFIG"}),
            allowed_config_sections=frozenset({"bgp"}),
        ),
    )
    data = b"sample entry"
    bundle = store.raw_outputs(CASE)
    digest = bundle.put(data)
    obs_request = ReadRequest(
        case_id=CASE, device="EXAMPLE", request_id="example-read",
        operation="READ_DEVICE_CONFIG", args={"section": "bgp"},
    )
    observation = ObservationRecord(
        case_id=CASE, request_id=obs_request.request_id, observation_id="obs:example-read",
        device=obs_request.device, operation=obs_request.operation, request=obs_request,
        collected_at=datetime.now(UTC), status="SUCCEEDED", raw_archive_status="AVAILABLE",
        payload={"command": "show running-config bgp"},
        raw_output_refs=(RawOutputRef(
            stream="stdout", digest=digest, capture_complete=True, captured_bytes=len(data),
        ),),
    )
    with store.transaction() as tx:
        tx.create(case)
        tx.append_observation(observation)
        tx.append_evidence(EvidenceRecord(
            evidence_id=f"ev:{observation.observation_id}:raw-cli", case_id=CASE,
            observation_id=observation.observation_id, subject_key="archive fixture",
            origin="EXPLICIT_CONFIG", fact={"kind": "raw_cli", "archive_digest": digest},
            coverage=Coverage(domain="fixture", completeness="PARTIAL", negative_proof="OPEN_WORLD"),
            version=VersionAnchor(observed_at=observation.collected_at),
            parser_version="fixture",
        ))
    roles = AgentRoleRegistry.from_package()
    hooks = runtime_hooks(
        roles=roles, read_gateway=None, capabilities=containerlab_capabilities(),
        epochs=ContextEpochs(), store=store, allow_model_raw_output=allow_raw,
    )
    wires = []

    async def mock(request):
        wires.append(json.loads(request.content))
        name, args = ("read_observation", {
            "observation": observation.observation_id, "byte_range": [0, len(data)],
        }) if len(wires) == 1 else ("wait", {})
        return httpx.Response(200, json={
            "id": "completion", "created": 0, "model": "offline", "object": "chat.completion",
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "only", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(args),
                }}],
            }}],
        })

    model = _production_mock(monkeypatch, mock, store, roles, hooks)
    outcome = await run_case(
        store, CASE, root=ROOT, roles=roles, invoke=model.invoke,
        limits={"deadline": time() + 10, "token_bound": 1000},
        quotas={BudgetResource.LLM_CALL: 5, BudgetResource.LLM_TOKEN: 5000,
                BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: len(data),
                BudgetResource.MODEL_RAW_BYTES: len(data)},
        **hooks,
    )
    assert outcome["reason_code"] == "GLOBAL_QUIESCENCE"
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        rows = tx.diagnosis_events(CASE)
        [restore] = [event for event in rows if event.get("name") == "read_observation"
                     and event["kind"] == "action"]
        [receipt] = [json.loads(row["content"]) for row in wires[1]["messages"] if row["role"] == "tool"]
        assert receipt["outcome"] == restore["outcome"]
        if allow_raw:
            assert restore["outcome"] == "EXECUTED"
            raw = restore["result"]
            assert raw["text"] == data.decode()
            pin = raw["material_ref"]
            assert tx.span(CASE, pin).retained_by == restore["actor"]
            context = json.loads(wires[1]["messages"][-1]["content"])
            assert pin in context["workbench"]["material_refs"]
            assert receipt["result"]["material_ref"] == pin
            assert sum((row.get("content") or "").count(data.decode()) for row in wires[1]["messages"]) == 1
            assert any(row["kind"] == "material_delivered" and pin in row["refs"] for row in rows)
            _, ledger = tx.budget(CASE)
            assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len(data)
            assert ledger.used[BudgetResource.ARCHIVE_SCAN_BYTES] == len(data)
        else:
            assert receipt["reason_code"] == restore["reason_code"] == "ARCHIVE_TEXT_DISABLED"
            assert restore["outcome"] == "REJECTED" and "result" not in receipt
            assert receipt["guidance"] and not tx.spans(CASE)
            ledger = tx.budget(CASE)[1]
            assert ledger.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
            assert ledger.used.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0) == 0
            assert data.decode() not in json.dumps(wires)
