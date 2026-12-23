"""Offline GDA recovery feedback on actual native exchanges."""

import json
import os
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import CAPTURE, A
from test_runtime_evaluation import CASE, GDA

from anthill.agents.registry import AgentRoleRegistry
from anthill.context.feedback import recovery_guidance
from anthill.host import loop
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_real_sdk_guard_and_budget(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "guard.db")
    submitted = []
    _, wires, _ = await run_captures(
        store,
        monkeypatch,
        lambda _: [read("ip addr") if len(submitted) == 1 else A],
        CAPTURE,
        submitted=submitted,
    )
    assert len(wires) == loop.NO_PROGRESS_LIMIT + 1
    assert "stall_feedback" not in wires[2]
    assert "O1 第1～1行" in wires[5]["stall_feedback"]["guidance"]
    assert "重复读取被拒" in wires[-1]["stall_feedback"]["guidance"]
    assert wires[-1]["stall_feedback"]["remaining_corrections"] == 1
    with store.transaction(write=False) as tx:
        assert tx.diagnosis_events(CASE)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


def test_q46_archive_wire_and_progress():
    root = Path(
        os.environ.get(
            "ANTHILL_Q46_ROOT", ".anthill_runs/session-20261223-011753/20261223-012722-Q46"
        )
    )
    if not root.is_dir():
        pytest.skip("Private Q46 archive unavailable")
    store = SQLiteDomainStore(root / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        [case] = tx.case_ids()
        requests = [
            e["payload"] for e in tx.diagnosis_events(case) if e["kind"] == "provider_request"
        ]
    roles = AgentRoleRegistry.from_package()
    backend = OpenAIStructuredModel(
        Mock(),
        roles=roles,
        api_key=None,
        base_url="https://api.deepseek.com",
        model=None,
        deepseek_thinking=False,
    )
    role = roles.get(GDA)
    for turn in range(80, 92):
        # One task interpretation precedes the 91 agent decisions.
        body = json.loads((root / "sdk" / f"{turn + 1:04}-request.json").read_bytes())["body"]
        messages = body["messages"]
        original = json.loads(messages[-1]["content"])
        visible = deepcopy(original)
        visible["projection"]["native_history"] = messages[1:-1]
        notice = visible["stall_feedback"]
        # Use just the Host notice, before suggestions were added on the original wire.
        notice["guidance"] = notice["guidance"].splitlines()[0]
        guidance = recovery_guidance(visible, body["tools"])
        assert "O16 第1～120行" in guidance and "O13 第1～120行" in guidance
        if turn in (84, 85, 86, 87, 88, 90, 91):
            assert "重复读取被拒" in guidance
        else:
            assert "缓存" in guidance
        notice["guidance"] = guidance
        manifest = requests[turn]["presentation"]
        bound = manifest["input_limit"] + manifest["output_reserve"] + manifest["safety_reserve"]
        cost, candidate, *_ = backend._render(
            role, role.instructions, visible, body["tools"], bound
        )
        assert not cost.blocked and cost.hard == manifest["input_limit"]
        assert candidate["tool_choice"] == body["tool_choice"]
        assert candidate["messages"][1:-1] == messages[1:-1]
        assert candidate["tools"] == body["tools"]
        actual = json.loads(candidate["messages"][-1]["content"])
        original["stall_feedback"]["guidance"] = guidance
        assert actual == original
    assert notice["remaining_corrections"] == 1
    with store.transaction(write=False) as tx:
        history = tx.history(case, "A2")
        inputs = loop._read_inputs(tx, case, "A2", history)
        for offset in range(16):
            batch = history[: len(history) - 15 + offset]
            invocation = tx.invocation(case, batch[-1][1][0]["turn"])
            assert (
                loop._no_progress_rounds(
                    tx,
                    case,
                    "A2",
                    tx.instances(case)["A2"]["task_id"],
                    batch,
                    invocation["basis"],
                    invocation["menu"],
                    inputs,
                )
                == offset
            )
        assert tx.diagnosis_events(case)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


def test_feedback_uses_only_latest_matching_receipts():
    calls, tools, rows = [], [], []
    for i in range(5):
        key = f"call_{i}"
        args = {"observation": f"O{i + 1}", "purpose": "private purpose", "byte_range": [0, 3]}
        calls.append(
            {
                "id": key,
                "type": "function",
                "function": {
                    "name": "read_observation",
                    "arguments": json.dumps(args),
                },
            }
        )
        receipt = {
            "name": "read_observation",
            "outcome": "EXECUTED",
            "result": {
                "observation_id": args["observation"],
                "byte_range": [0, 3],
                "status": "OK",
                "text": "abc",
                "reused": True,
            },
        }
        row = {"name": "read_observation", "ordinal": i, "native_tool_call_id": key}
        if i == 1:
            row["reason_code"] = "REPEATED_READ_NO_NEW_MATERIAL"
            receipt = {
                "name": row["name"],
                "outcome": "REJECTED",
                "reason_code": row["reason_code"],
            }
        if i == 2:
            receipt["result"]["window_truncated"] = True
        tools.append({"role": "tool", "tool_call_id": key, "content": json.dumps(receipt)})
        rows.append(row)
    view = {
        "native_history": [{"role": "assistant", "tool_calls": calls}, *tools],
        "feedback": rows,
    }
    ctx = {
        "capability": GDA,
        "owner": "A2",
        "instance_handle": "A2",
        "events": [],
        "projection": view,
        "stall_feedback": {"reason_code": "REPEATED_NO_PROGRESS", "guidance": "original"},
    }
    menu = [{"function": {"name": "read_observation"}}]
    original = deepcopy(ctx)
    text = recovery_guidance(ctx, menu)
    assert ctx == original
    assert "O1 字节[0, 3)（已返回缓存原文）" in text
    assert "O2 字节[0, 3)（重复读取被拒" in text
    assert "O4 " in text and "O3 " not in text and "O5 " not in text
    assert "private purpose" not in text and "abc" not in text
    assert "上轮读取请求" not in recovery_guidance(ctx | {"owner": "A1"}, menu)
    assert recovery_guidance(ctx | {"backlog": 1}, menu) is None
    # Call IDs may recur across turns. Never take a body from an older batch.
    view["native_history"].append({"role": "assistant", "tool_calls": calls})
    assert "上轮读取请求" not in recovery_guidance(ctx, menu)
