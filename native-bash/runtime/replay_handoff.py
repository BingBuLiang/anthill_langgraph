"""Replay the 19:45 Q1 responses locally through SDK, Docker and Host admission."""

import argparse
import json
from pathlib import Path
from uuid import uuid4

import httpx
from replay_receipts import docker_replay
from replay_scoping import run_offline

from anthill.host.grounding import content_receipt
from anthill.infrastructure.agent_backends.messages_mock import completion
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from scripts.dsh_trace import export


def replay(trace, question, mode):
    groups = {}
    for row in map(json.loads, (trace / "dsh.jsonl").read_text().splitlines()):
        data = row["data"]
        if row["kind"] == "usage":
            group = groups[data["index"]] = []
        if row["kind"] == "tool":
            group.append((data["name"], data["args"]))
    commands = [a["command"] for group in groups.values() for name, a in group if name == "bash"]
    original = json.loads((trace / (trace.name + ".json")).read_text())["diagnosis_trace"]
    actions = [e for e in original if e["kind"] == "action" and e["name"] == "bash"]
    assert len(commands) == len(actions) == 16
    recorded, matched = docker_replay(commands, actions)
    directory = Path(".workspace") / f"offline-handoff-{mode}-{uuid4().hex[:8]}-Q1"
    requests = []
    sequence = list(range(1, 31))
    if mode == "lean":
        sequence = [i for i in sequence if i not in (11, 27)]
    refs = groups[29][0][1]["references"]
    assert len(refs) == 12
    if mode == "early":
        sequence = list(range(1, 21))
        refs = ["Core_SW_01", "Core_SW_02", "e9", "e10"]

    def model(request):
        i = sequence[len(requests)]
        requests.append(json.loads(request.content))
        if mode == "lean" and i in (4, 23):
            calls = [
                (name, args)
                for name, args in groups[i]
                if args.get("evidence_id") not in ("E1", "E10")
            ]
        elif mode == "early" and i >= 17:
            if i == 17:
                assert len(requests[-1]["tools"]) > 1  # no forced handoff
                calls = ("handoff", dict(receiver="GDA", references=refs))
            else:
                calls = ("read_evidence", dict(evidence_id={18: "E1", 19: "E5", 20: "E6"}[i]))
        elif mode == "mixed" and i == 29:
            calls = (
                "handoff",
                dict(receiver="GDA", references=refs + ["absent-node", "absent-edge"]),
            )
        else:
            path = next((trace / "sdk").glob(f"{i:04d}-*.response.sse"))
            return httpx.Response(200, content=path.read_bytes())
        return httpx.Response(200, text="".join(completion(i, calls, 10)))

    run_offline(question, directory, len(sequence), recorded, model)
    export(directory)
    index = directory / "index.html"
    index.write_text(
        index.read_text().replace("</style>", f"</style><p>Offline Q1 · {mode}</p>", 1)
    )
    tools = [
        x["data"]
        for x in map(json.loads, (directory / "dsh.jsonl").read_text().splitlines())
        if x["kind"] == "tool"
    ]
    sent = next(t["result"] for t in tools if t["name"] == "handoff")
    received = json.loads(
        requests[17 if mode == "early" else -1]["messages"][0]["content"][0]["text"]
    )["messages"][0]
    print(mode, len(requests), matched, sent, received["references"])
    assert len(requests) == len(sequence) and len(matched) == (10 if mode == "early" else 16)
    assert not any(t["name"] == "query_topology" for t in tools)
    assert sent["accepted_references"] == received["references"] == refs
    assert [e["invalid_refs"][0] for e in sent["excluded_references"]] == (
        ["absent-node", "absent-edge"] if mode == "mixed" else []
    )
    if mode == "lean":
        assert [t["args"]["evidence_id"] for t in tools if t["name"] == "read_evidence"] == [
            "E11",
            "E12",
            "E13",
        ]
        store = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
        with store.transaction(write=False) as tx:
            (case,) = tx.case_ids()
            turns = [e["turn"] for e in tx.diagnosis_events(case) if e["kind"] == "invoked"]
            first = content_receipt(tx, case, "A1")
            other = content_receipt(tx, case, "A2")
            # Only E11-E13 needed a full read. Their first verified delivery
            # was the response to the read batch, not the earlier filtered hits.
            for i in range(1, 14):
                ref = f"E{i}"
                assert first(ref) and not other(ref)
                assert (turns.index(first(ref)) == sequence.index(24)) == (i >= 11)
    assert all(e["reason"] and e["code"] for e in sent["excluded_references"])
    assert all(matched[:15])
    assert not any("Missing:" in t["result"].get("message", "") for t in tools)
    expected = [
        "UPDATED",
        "UPDATED",
        "UPDATED",
        "UPDATED",
        "PARTIAL",
        "UPDATED",
        None,
    ]
    writes = [t["result"].get("status") for t in tools if t["name"] == "record_topology"]
    assert writes == (expected[:3] if mode == "early" else expected)
    (directory / "replay-check.json").write_text(
        json.dumps(
            dict(
                mode=mode,
                original_turns=sequence,
                matched_bash=matched,
                handoff=sent,
                received=received["references"],
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("question", type=Path)
    parser.add_argument(
        "--mode", choices=["original", "lean", "mixed", "early"], default="original"
    )
    replay(**vars(parser.parse_args()))
