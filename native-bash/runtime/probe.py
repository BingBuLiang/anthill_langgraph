"""Offline only. Real SDK + native agent loop, synthetic provider, real SQLite tools."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from scenario import CASE, Scenario

from anthill.host.history import GENERAL, SCOPING, VERIFIER, delivery_receipt
from anthill.host.workspace import Workspace
from anthill.infrastructure.agent_backends.harness import HarnessBackend

HERE = Path(__file__).resolve().parent


def bash(command):
    return "bash", dict(
        purpose="Check endpoint state and private workspace continuity.", command=command
    )


def steps():
    yield (
        SCOPING,
        [
            [
                bash("cat LEFT/ip_addr.txt; echo private-s >/workspace/work/check"),
                bash("cat RIGHT/ip_addr.txt"),
            ],
            [
                (
                    "record_topology",
                    dict(
                        sources=["task:question"],
                        basis="unresolved",
                        note="Check adjacency.",
                        nodes=[dict(id=n, type="device") for n in ("LEFT", "RIGHT")],
                        relations=[dict(source="LEFT", relation="connected_to", target="RIGHT")],
                    ),
                ),
                bash("cat /workspace/work/check"),
            ],
            [
                ("record_evidence", dict(path=f"{device}/ip_addr.txt", line_ranges=[[1, 1]]))
                for device in ("LEFT", "RIGHT")
            ],
            ("handoff", dict(receiver="GDA", references=["E1"])),
        ],
    )
    yield (
        GENERAL,
        [
            bash(
                "test ! -f /workspace/work/check && "
                "echo private-g >/workspace/work/check && grep -rn DOWN ."
            ),
            ("record_evidence", dict(path="LEFT/ip_addr.txt", line_ranges=[[1, 1]])),
            [("read_evidence", dict(evidence_id=ref)) for ref in ("E1", "E2")],
            (
                "update_hypothesis",
                dict(
                    hypotheses=[dict(mechanism="Link state blocks delivery.", sources=["E1", "E2"])]
                ),
            ),
            ("request", dict(receiver=VERIFIER, hypothesis="H1")),
        ],
    )
    yield (
        VERIFIER,
        [
            bash(
                "test ! -f /workspace/work/check && "
                "echo private-v >/workspace/work/check && cat LEFT/ip_addr.txt"
            ),
            [
                ("read_evidence", dict(evidence_id="E1")),
                ("update_claim", dict(claims=[dict(statement="Premature claim.", sources=["E1"])])),
            ],
            (
                "update_claim",
                dict(claims=[dict(statement="The link is reported down.", sources=["E1"])]),
            ),
            (
                "report",
                dict(
                    request_id="",
                    references=["C1"],
                    coverage="PARTIAL",
                    verdict="SUPPORTED",
                    reason="State only.",
                ),
            ),
        ],
    )
    yield (
        GENERAL,
        [
            bash("cat /workspace/work/check"),
            (
                "update_hypothesis",
                dict(
                    hypotheses=[dict(ref="H1@1", mechanism="Local link state blocks transmission.")]
                ),
            ),
            ("request", dict(receiver=VERIFIER, hypothesis="H1")),
        ],
    )
    yield (
        VERIFIER,
        [
            bash("cat /workspace/work/check"),
            ("read_evidence", dict(evidence_id="E1")),
            ("update_claim", dict(claims=[dict(statement="Link status is down.", sources=["E1"])])),
            (
                "report",
                dict(
                    request_id="",
                    references=["C2"],
                    coverage="PARTIAL",
                    verdict="SUPPORTED",
                    reason="State only.",
                ),
            ),
        ],
    )
    yield (
        GENERAL,
        [
            bash("cat /workspace/work/check"),
            (
                "save_diagnosis",
                dict(
                    kind="PARTIAL",
                    summary="Link down.",
                    sources=["E1"],
                    unresolved=["Cause unknown."],
                ),
            ),
        ],
    )


async def probe(root, trace):
    ws = Workspace(CASE)
    scenario = Scenario(root, ws)
    rows = {"request": [], "response": [], "notification": []}
    requests = rows["request"]
    summaries = []
    usage = []
    sessions = set()

    def charge(actor, tokens, cap, compact):
        assert len(usage) < 32 and sum(usage) + tokens + cap <= 1_200_000
        usage.append(tokens + 20)
        if compact:
            summaries.append(len(usage) - 1)

    class ProbeBackend(HarnessBackend):
        def log(self, actor, kind, data):
            rows[kind].append(data)

    try:
        with ProbeBackend(os.environ["DSH_BIN"], lambda role, body: script.pop(0)) as runtime:
            with (runtime.root / "patch.yml").open("a") as out:
                out.write((HERE / "isolated.yml").read_text())
            for role, script in steps():
                prompt = scenario.prepare(role)
                actor = scenario.actor
                if role == VERIFIER:
                    script[-1][1]["request_id"] = scenario.events[0]["message"]["message_id"]
                before = len(requests)
                calls = sum(len(x) if isinstance(x, list) else 1 for x in script)
                script.append("Yield")
                result = await asyncio.wait_for(runtime.run_session(scenario, prompt, charge), 25)
                assert not script and result.final_response == "Yield"
                assert sum(e["type"] == "tool/call" for e in result.events) == calls
                assert requests[before]["messages"][-1]["content"][0]["text"] == prompt
                if role == SCOPING:
                    for offset in (1, 2, 3):
                        assistant, user = requests[before + offset]["messages"][-2:]
                        ids = [b["id"] for b in assistant["content"] if b["type"] == "tool_use"]
                        assert len(set(ids)) == 2
                        assert [b["tool_use_id"] for b in user["content"]] == ids
                if role == GENERAL and actor not in sessions:
                    with scenario.store.transaction(write=False) as tx:
                        for ref in ("E1", "E2"):
                            assert delivery_receipt(tx, CASE, actor, ref)
                if role == VERIFIER and actor not in sessions:
                    premature = requests[before + 2]["messages"][-1]["content"][1]
                    feedback = json.loads(premature["content"][0]["text"])
                    assert feedback["status"] == "FAILED" and "read_evidence" in str(feedback)
                    retry = requests[before + 3]["messages"][-1]["content"][0]
                    assert json.loads(retry["content"][0]["text"])["status"] == "RECORDED"
                if actor in sessions:
                    text = requests[before + 1]["messages"][-1]["content"][0]["content"][0]["text"]
                    assert json.loads(text)["output"] == (
                        "private-v\n" if role == VERIFIER else "private-g\n"
                    )
                    if role == VERIFIER:
                        assert "H1@2" in prompt
                    if role == GENERAL:
                        assert "grep -rn DOWN" in str(requests[before])
                sessions.add(actor)
                print("idle", actor, len(result.events))
            assert len(sessions) == 3
            for text in ("padding " * 65000, "Continue after compression"):
                script = ["Yield"]
                result = await asyncio.wait_for(runtime.run_session(scenario, text, charge), 25)
                assert result.final_response == "Yield"
            assert len(summaries) == 1 and "Mock checkpoint" in str(requests[-1])
            assert len(str(requests[-1])) < len(str(requests[summaries[0]])) // 2
            print("summary indices", summaries)
            print(
                "requests",
                len(requests),
                "notifications",
                len(rows["notification"]),
                "synthetic tokens",
                sum(usage),
            )
            if trace:
                trace.mkdir(mode=0o700)
                for kind, values in rows.items():
                    (trace / f"{kind}s.jsonl").write_text(
                        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in values)
                    )
    finally:
        await ws.retire({})
        ws.temp.cleanup()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        if not __debug__:
            raise RuntimeError("Run with assertions enabled")
        asyncio.run(
            asyncio.wait_for(
                probe(Path(tmp), Path(sys.argv[1]) if len(sys.argv) > 1 else None), 100
            )
        )
