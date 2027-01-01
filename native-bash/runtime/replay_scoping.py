"""Replay Q1's exact SSE and archived Bash results. No model network or command execution."""

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx

from anthill.host.bash import Worker
from anthill.infrastructure.agent_backends import deepseek_live
from anthill.infrastructure.agent_backends.messages_mock import completion
from scripts.dsh_trace import export
from scripts.run_ctbench import main


def record_links(i, body):
    """Scripted alternative once both LLDP tables have been delivered."""
    devices = ["Core_SW_01", "Core_SW_02"]
    if i == 5:
        return [
            (
                "record_evidence",
                dict(path=f"{d}/display_lldp_neighbor_brief.txt", line_ranges=[[3, 4]]),
            )
            for d in devices
        ]
    if i == 6:
        return [("read_evidence", dict(evidence_id=e)) for e in ("E1", "E2")]
    if i == 7:
        nodes = [dict(id=d, type="device") for d in devices]
        links = []
        for port in ("GE1/0/1", "GE1/0/2"):
            for d in devices:
                nodes.append(
                    dict(id=f"{d}:{port}", type="interface", properties=dict(device=d, name=port))
                )
            links.append(
                dict(
                    source=f"{devices[0]}:{port}",
                    relation="connected_to",
                    target=f"{devices[1]}:{port}",
                )
            )
        return "record_topology", dict(
            nodes=nodes, relations=links, sources=["E1", "E2"], basis="observed"
        )
    if i == 8:
        result = json.loads(body["messages"][-1]["content"][0]["content"][0]["text"])
        assert result["status"] == "UPDATED", result
        return "query_topology", dict(purpose="Confirm both physical connections before handoff.")
    if i == 9:
        result = json.loads(body["messages"][-1]["content"][0]["content"][0]["text"])
        refs = [row["id"] for row in result["nodes"] + result["edges"]]
        assert len(refs) == 8
        return "handoff", dict(receiver="GDA", references=refs)
    if i == 10:
        task = json.loads(body["messages"][-1]["content"][0]["text"])
        assert task["messages"] and "root cause" in task["question"]
        return "query_topology", dict(purpose="Review the physical handoff.")
    return "read_evidence", dict(evidence_id=f"E{i - 10}")


def run_offline(question, directory, limit, recorded, model):
    # Only the local CTBench server uses a real socket. Replace the entire HTTP
    # client in the model adapter and supply a dummy key, never a real dotenv.
    offline = SimpleNamespace(
        AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(model))
    )
    with (
        patch.object(Worker, "run", recorded),
        patch.object(deepseek_live, "httpx", offline),
        patch.dict(
            os.environ,
            OPENAI_API_KEY="offline-only",
            OPENAI_BASE_URL="https://api.deepseek.com",
            CTBENCH_CASE_CALL_LIMIT_ENABLED="true",
            CTBENCH_CASE_CALL_LIMIT=str(limit),
            CTBENCH_CASE_TIMEOUT_SECONDS="480",
            CTBENCH_CASE_FINALIZATION_RESERVE_SECONDS="0",
        ),
    ):
        main(
            [
                str(question),
                "--server",
                "http://127.0.0.1:" + os.environ.get("CTBENCH_PORT", "18082"),
                "--question",
                "1",
                "--runtime",
                "dsh",
                "--dotenv",
                os.devnull,
                "--archive-sdk",
                "--run-dir",
                str(directory),
            ]
        )


def replay(trace, question, *, exhaust=False, record=False):
    history = [json.loads(line) for line in (trace / "dsh.jsonl").read_text().splitlines()]
    commands = [row["data"]["args"]["command"] for row in history if row["kind"] == "tool"]
    original = json.loads((trace / (trace.name + ".json")).read_text())
    actions = [e for e in original["diagnosis_trace"] if e["kind"] == "action"]
    assert len(commands) == len(actions) == 48
    directory = Path(".workspace") / ("offline-scoping-" + uuid4().hex[:10] + "-Q1")
    limit = 12 if record else 30
    requests = []
    executed = 0

    async def recorded(worker, command, *args, **kwargs):
        nonlocal executed
        assert command == commands[executed]
        action = actions[executed]
        executed += 1
        return {**action["feedback"], **action["runtime_facts"]}

    def model(request):
        body = json.loads(request.content)
        requests.append(body)
        i = len(requests)
        assert i <= limit
        if i <= (4 if record else 28):
            return httpx.Response(
                200, content=(trace / "sdk" / f"{i:04d}-A1.response.sse").read_bytes()
            )
        if record:
            action = record_links(i, body)
        elif i == 29 or exhaust:
            assert [t["name"] for t in body["tools"]] == ["handoff"]
            if exhaust:
                action = [("handoff", dict(receiver="GDA", references=[])), ("unknown", {})]
            else:
                action = ("handoff", dict(receiver="GDA", references=[]))
        else:
            task = json.loads(body["messages"][-1]["content"][0]["text"])
            assert task["messages"] and "root cause" in task["question"]
            action = ("query_topology", dict(purpose="Review the scope passed by Scoping."))
        return httpx.Response(200, text="".join(completion(i, action, 10)))

    run_offline(question, directory, limit, recorded, model)
    assert executed == (8 if record else 48)
    assert len(requests) == limit
    events = json.loads((directory / (directory.name + ".json")).read_text())["diagnosis_trace"]
    first = json.loads(requests[0]["messages"][0]["content"][0]["text"])
    assert "root cause" not in str(first).lower() and "Vlanif120 VRRP dual-master" in str(first)
    notices = [
        i
        for i, req in enumerate(requests, 1)
        if any(
            b.get("text", "").startswith("Scoping progress:")
            for b in req["messages"][-1]["content"]
        )
    ]
    assert notices == ([4] if record else [4, 6, 9, 17, 25])
    progress = [e for e in events if e["kind"] == "scoping_progress"]
    calls = [e for e in events if e["kind"] == "action"]
    accepted = [e for e in calls if e["name"] == "handoff" and e["outcome"] == "ACCEPTED"]
    assert len(accepted) == (0 if exhaust else 1)
    assert events[-1]["reason_code"] == (
        "HANDOFF_ATTEMPTS_EXHAUSTED" if exhaust else "BUDGET_EXHAUSTED"
    )
    for i in range(executed):
        assert actions[i]["feedback"] == calls[i]["feedback"]
    if record:
        assert [i for i, e in enumerate(progress, 1) if e["knowledge_changed"]] == [5, 7]
        assert progress[6]["material_rounds_without_write"] == 0
        task = json.loads(requests[9]["messages"][0]["content"][0]["text"])
        assert len(task["messages"][0]["references"]) == 8
        assert all(e["feedback"]["status"] == "SUCCEEDED" for e in calls[-3:])
    else:
        assert [e["material_rounds_without_write"] for e in progress[:27]] == list(range(1, 28))
        assert not any(e["knowledge_changed"] for e in progress)
        assert [t["name"] for t in requests[27]["tools"]] == ["handoff"]
        rejected = [e for e in calls if e["outcome"] == "REJECTED"]
        assert len(rejected) == (6 if exhaust else 2)
        assert all(e["reason_code"] == "HANDOFF_REQUIRED" for e in rejected)
        results = requests[28]["messages"][-1]["content"]
        assert len(results) == 2 and all(b["is_error"] for b in results)
        assert all("HANDOFF_REQUIRED" in b["content"][0]["text"] for b in results)
        attempts = [
            e["handoff"]["attempt"] for e in events if e["kind"] == "invoked" and e.get("handoff")
        ]
        assert attempts == ([1, 2, 3] if exhaust else [1, 2])
    export(directory)
    index = directory / "index.html"
    label = f"Q1 离线回放 · 前 {4 if record else 28} 轮为归档响应，后续为脚本模拟 · 无付费调用"
    index.write_text(index.read_text().replace("</style>", f"</style><p>{label}</p>", 1))
    print(
        "offline Q1",
        len(requests),
        "requests",
        executed,
        "archived commands",
        notices,
        "reminders",
        len(accepted),
        "handoff",
        events[-1]["reason_code"],
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("question", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", action="store_true")
    mode.add_argument("--exhaust", action="store_true")
    replay(**vars(parser.parse_args()))
