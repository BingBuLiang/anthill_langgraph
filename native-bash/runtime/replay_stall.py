"""Offline Q81 replay. Feed archived observations to Scoping, never execute archived commands."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from anthill.ctbench.mock_q81 import Q81Model
from anthill.host.bash import Worker
from anthill.host.history import GENERAL, SCOPING, VERIFIER
from scripts.run_ctbench import main


def replay(trace, question):
    report = json.loads((trace / (trace.name + ".json")).read_text())
    actions = [e for e in report["diagnosis_trace"] if e["kind"] == "action"]
    assert len(actions) == 87 and all(a["name"] == "bash" for a in actions)
    commands = []
    for path in sorted((trace / "sdk").glob("*.response.sse")):
        events = [json.loads(s[5:]) for s in path.read_text().splitlines() if s.startswith("data:")]
        commands.append(
            json.loads("".join(e.get("delta", {}).get("partial_json", "") for e in events))
        )
    assert len(commands) == len(actions)
    # Historical Bash calls predate purpose. Deliberately vary only the annotation
    # on repeated commands, without attributing synthetic intent to the model.
    for number, args in enumerate(commands, 1):
        args["purpose"] = f"Offline replay {number}: verify repeat detection (synthetic)."
    index = 0
    run = Worker.run

    async def recorded(worker, command, *args, **kwargs):
        nonlocal index
        if index == len(actions):
            return await run(worker, command, *args, **kwargs)
        assert command == commands[index]["command"]
        event = actions[index]
        index += 1
        return {**event["feedback"], **event["runtime_facts"]}

    class Replay(Q81Model):
        def __call__(self, role, request):
            assert (
                request["model"] == "deepseek-flash" and request["thinking"]["type"] == "disabled"
            )
            assert "tool_choice" not in request and "temperature" not in request
            assert "Use exactly one tool" not in request["system"]
            assert (
                "observation_summary" not in request["system"]
                and "recall_context" not in request["system"]
            )
            assert "observation_bodies" not in request["system"]
            blocks = request["messages"][-1]["content"]
            block = blocks[0]
            if block["type"] == "text":
                task = json.loads(block["text"])
                if role == GENERAL:
                    assert "fault root causes" in task["question"] and task["messages"]
                else:
                    assert "40.1.1.20" in str(task["symptoms"])
                    if role == SCOPING:
                        assert "question" not in task and task["source_quotes"]
                    else:
                        assert "fault root causes" not in str(task)
                if role == VERIFIER:
                    assert task["messages"][0]["hypothesis"] == "H1@1"
            if role != SCOPING:
                return super().__call__(role, request)
            if not index:
                schemas = {t["name"]: t["input_schema"] for t in request["tools"]}
                for tool in ("bash", "read_cli"):
                    assert "purpose" in schemas[tool]["required"]
                return "bash", commands[0]
            feedback = json.loads(block["content"][0]["text"])
            if "output" not in feedback:
                return "Yield"
            prior = request["messages"][-2]["content"]
            assert next(b for b in prior if b["type"] == "tool_use")["input"] == commands[index - 1]
            if index == 75:
                assert "repeating the exact same tool call" in blocks[1]["text"]
            elif index in (77, 80):
                assert f"consecutive_calls: {index - 72}" in blocks[1]["text"]
            notice = feedback.pop("stall_feedback", None)
            offer = feedback.pop("handoff", None)
            assert feedback == actions[index - 1]["feedback"]
            if 75 <= index < 87:
                assert notice["reason_code"] == "SCOPING_STALLED"
                assert notice["remaining_corrections"] == 87 - index
            else:
                assert not notice
            if index == 87:
                assert offer["reason_code"] == "SCOPING_STALLED"
                assert [t["name"] for t in request["tools"]] == ["handoff"]
                return "handoff", dict(receiver="GDA", references=[])
            assert not offer
            return "bash", commands[index]

    directory = Path(".workspace") / ("offline-" + uuid4().hex[:10])
    with (
        patch.object(Worker, "run", recorded),
        patch("anthill.ctbench.mock_q81.Q81Model", Replay),
        patch.dict(
            os.environ,
            CTBENCH_CASE_CALL_LIMIT="120",
            CTBENCH_CASE_TIMEOUT_SECONDS="480",
            CTBENCH_CASE_FINALIZATION_RESERVE_SECONDS="0",
        ),
    ):
        status = main(
            [
                str(question),
                "--server",
                "http://127.0.0.1:" + os.environ.get("CTBENCH_PORT", "18082"),
                "--question",
                "81",
                "--runtime",
                "dsh-mock",
                "--dotenv",
                os.devnull,
                "--archive-sdk",
                "--run-dir",
                str(directory),
            ]
        )
    assert not status and index == 87
    events = json.loads((directory / (directory.name + ".json")).read_text())["diagnosis_trace"]
    assert any(e.get("name") == "handoff" and e.get("outcome") == "ACCEPTED" for e in events)
    assert any(e.get("name") == "report" and e.get("outcome") == "ACCEPTED" for e in events)
    assert "anthill.host.loop" not in sys.modules
    assert "anthill.context.projection" not in sys.modules
    assert "anthill.context.working_set" not in sys.modules
    trace_rows = json.loads((directory / "multi_agent_trace.json").read_text())["events"]
    reads = [row["investigation"] for row in trace_rows if "investigation" in row]
    assert len(reads) >= len(commands)
    for i, args in enumerate(commands):
        assert reads[i]["purpose"] == args["purpose"] and reads[i]["command"] == args["command"]
        assert reads[i]["result"] == actions[i]["feedback"]
    samples = directory / "sdk"
    samples.mkdir(mode=0o700)
    with (directory / "dsh.jsonl").open() as stream:
        requests = (r for r in map(json.loads, stream) if r["kind"] == "request")
        for number, row in enumerate(requests, 1):
            if (
                number in (1, 75, 76, 78, 81, 87, 88)
                or row["data"]["messages"][-1]["content"][0]["type"] == "text"
            ):
                (samples / f"{number:04d}-{row['actor']}.request.json").write_text(
                    json.dumps(row["data"], indent=2, ensure_ascii=False)
                )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    replay(Path(sys.argv[1]), Path(sys.argv[2]))
