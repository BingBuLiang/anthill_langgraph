"""Static captured input through the production Case, SDK, SQLite and trace.

The unversioned historical SDK/SQLite archive is not an execution fixture for the
new protocol. The tracked read-only capture remains the actual observation source.
"""

import json

import httpx
from test_runtime_provider import install_transport

from anthill.case.application import VerificationCaseApplication
from anthill.case.commands import StartDiagnosisCommand
from anthill.network.reads import READ_CLI
from anthill.host.policy import HostPolicy
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry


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
        domain_store=store, model_factory=factory, allow_model_raw_output=True,
    )
    result = await app.start(StartDiagnosisCommand(
        case_id="case:offline-capture", scenario_id=scenario.scenario_id,
        question=scenario.question, requested_read_devices=devices,
    ))
    if errors:
        raise errors[0]
    return result, store, wires
