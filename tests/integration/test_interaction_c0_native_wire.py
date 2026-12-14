"""Static captured input through the production Case, SDK, SQLite and trace.

The unversioned historical SDK/SQLite archive is not an execution fixture for the
new protocol. The tracked read-only capture remains the actual observation source.
"""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import httpx
from test_runtime_provider import install_transport

from anthill.case.application import VerificationCaseApplication
from anthill.case.commands import StartDiagnosisCommand
from anthill.host.resources import BudgetResource
from anthill.network.reads import READ_CLI
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

ROOT = Path(__file__).resolve().parents[2]


def response(*actions):
    return httpx.Response(200, json={
        "id": "offline", "model": "mock", "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "reasoning_content": "PRIVATE_REASONING",
            "tool_calls": [
                {"id": f"call-{i}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}
                for i, (name, args) in enumerate(actions)
            ],
        }}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    })


def assert_native_history(body, actor, history, deliveries=()):
    """Match each private assistant turn and its ordered results to the completed SQLite turns."""
    system, *native, user = body["messages"]
    assert (system["role"], user["role"]) == ("system", "user")
    assert not json.loads(user["content"])["workbench"].get("native_history")
    for index, (reply, actions) in enumerate(history):
        if deliveries and deliveries[index]:
            item = native.pop(0)
            assert item["role"] == "user"
            assert json.loads(item["content"]) == {"historical_events": deliveries[index]}
        assert reply["role"] == "assistant" and native.pop(0) == reply
        for call, action in zip(reply["tool_calls"], actions, strict=True):
            tool = native.pop(0)
            assert tool["role"] == "tool" and tool["tool_call_id"] == call["id"]
            event = json.loads(tool["content"])
            assert action["actor"] == actor and event["name"] == call["function"]["name"]
            assert not {"turn", "ordinal", "actor", "kind"} & event.keys()
            assert event["outcome"] == action["outcome"]
    assert not native


async def diagnose(tmp_path, monkeypatch, environment, scenario, mock):
    wires, errors = [], []

    async def upstream(request):
        body = json.loads(request.content)
        ctx = json.loads(body["messages"][-1]["content"])
        wires.append((body, ctx))
        if "capability" not in ctx:
            return response(("interpret_task", {}))
        try:
            return await mock(body, ctx)
        except Exception as error:
            errors.append(error)
            raise

    install_transport(monkeypatch, upstream)
    store = SQLiteDomainStore(tmp_path / "case.sqlite3")
    def factory(trace, roles):
        return OpenAIStructuredModel(
            trace, roles=roles, model="mock", api_key="offline-unshared-credential",
            base_url="https://offline.invalid/v1", context_limit_tokens=8192,
        )

    devices = frozenset(environment.command_catalog)
    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=devices, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(x.upper() for x in scenario.excluded_fault_devices),
        ),
        domain_store=store, model_factory=factory, allow_model_raw_output=True, workbench_enabled=True,
    )
    result = await app.start(StartDiagnosisCommand(
        case_id="case:offline-capture", scenario_id=scenario.scenario_id,
        question=scenario.question, requested_read_devices=devices,
    ))
    if errors:
        raise errors[0]
    return result, store, wires


async def test_recorded_observation_runs_once_and_remains_authoritative_after_provider_failure(
    tmp_path, monkeypatch,
):
    capture = ROOT / "CTBench_question/37/PE3/display_interface_brief.txt"
    content = capture.read_text(encoding="utf-8")
    calls = []

    class Replay:
        async def request(self, path, payload=None):
            if path == "/ip/health":
                result = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                result = {"status": "success", "question_id": 37, "devices": ["PE3"],
                          "device_count": 1}
            else:
                pair = (payload["device_name"], payload["command"])
                assert pair == ("PE3", "display interface brief")
                calls.append(pair)
                result = {"status": "success", "device_name": "PE3",
                          "command_executed": pair[-1], "result": content}
            return HTTPReply(200, json.dumps(result).encode())

    environment = CTBenchEnvironment(Replay(), 37, {"PE3": ("display interface brief",)})
    source = CTBenchCase.load(ROOT / "CTBench_question/q37_full_question_information.json")
    # Keep the captured case identity and observations but pin this test to one benign
    # observation; full historical cognition and all old tool payloads are retired.
    scenario = replace(source, question="Traffic from PE3 cannot reach 192.0.2.10.")
    attempts = Counter()

    async def provider(body, ctx):
        actor = ctx["instance_handle"]
        attempts[actor] += 1
        if attempts[actor] == 1:
            assert [m["role"] for m in body["messages"]] == ["system", "user"]
            return response(("read_cli", {
                "device": "PE3", "command": "display interface brief",
                "purpose": "Read local interface status.",
            }))
        return httpx.Response(503, json={"error": {"message": "offline provider failure"}})

    result, store, wires = await diagnose(tmp_path, monkeypatch, environment, scenario, provider)
    assert len(calls) == 1
    assert result.termination["reason_code"] == "PROVIDER_ERROR"
    with store.transaction(write=False) as tx:
        [observed] = tx.observations(result.case_id)
        assert observed.device == "PE3"
        ledger = tx.budget(result.case_id)[1]
        assert ledger.used[BudgetResource.NETWORK_READ] == 1
        body, ctx = wires[-1]
        actor = ctx["instance_handle"]
        history = tx.history(result.case_id, actor)
        assert len(history) == 1 and history[0][1][0]["name"] == "read_cli"
        assert_native_history(body, actor, history)
        assert "PRIVATE_REASONING" not in str(history)
    data = recover_diagnosis_trace(store, result.case_id)
    assert data["checkpoint_status"] == "COMPLETE" and data["diagnosis_result"] is None
    assert len(wires) >= 2 and "PRIVATE_REASONING" not in str(wires)
