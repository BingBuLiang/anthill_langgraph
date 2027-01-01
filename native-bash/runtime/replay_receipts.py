"""Offline Q1 SDK replay with the original Bash outputs, including two counterfactuals."""

import argparse
import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
from replay_scoping import run_offline

from anthill.host.bash import Worker
from anthill.host.grounding import received_content
from anthill.infrastructure.agent_backends.messages_mock import completion
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from scripts.dsh_trace import export


def docker_replay(commands, actions, *, truncate=None):
    # Old runs lack access events. Only re-execute the two reviewed sequences in
    # Docker. Never execute an arbitrary command from a supplied archive.
    if sha256(json.dumps(commands).encode()).hexdigest() not in {
        "6dce436a8aeef346ed40e72a793a23a1254616c72a72cad420228ef7c291c1dd",
        "3820bd7aececec0c9c82207b9329c915bec4d1888e8a8416f74b434701333d85",
    }:
        raise ValueError("Unreviewed command sequence")
    run = Worker.run
    matched = []

    async def recorded(worker, command, *args, **kwargs):
        i = len(matched)
        if command != commands[i]:
            raise ValueError("Unexpected replay command")
        fresh = await run(worker, command, *args, **kwargs)
        value = {**actions[i]["feedback"], **actions[i]["runtime_facts"]}
        same = all(
            fresh[k] == value[k]
            for k in (
                "snapshot_id",
                "stdout",
                "stderr",
                "exit_code",
                "truncated",
                "output",
            )
        )
        matched.append(same)
        value["accessed"] = fresh.get("accessed") if same else None
        if truncate == i + 1:
            value["truncated"] = True
        return value

    return recorded, matched


def replay(trace, question, mode):
    history = [json.loads(line) for line in (trace / "dsh.jsonl").read_text().splitlines()]
    commands = [
        x["data"]["args"]["command"]
        for x in history
        if x["kind"] == "tool" and x["data"]["name"] == "bash"
    ]
    original = json.loads((trace / (trace.name + ".json")).read_text())["diagnosis_trace"]
    actions = [e for e in original if e["kind"] == "action" and e["name"] == "bash"]
    assert len(commands) == len(actions) == 19
    directory = Path(".workspace") / f"offline-receipts-{mode}-{uuid4().hex[:8]}-Q1"
    requests = []
    recorded, matched = docker_replay(
        commands, actions, truncate=5 if mode == "truncated" else None
    )

    def model(request):
        body = json.loads(request.content)
        requests.append(body)
        i = len(requests)
        assert i <= 30
        if mode == "no-read" and i == 20:
            action = ("query_topology", dict(purpose="Check existing physical scope."))
            return httpx.Response(200, text="".join(completion(i, action, 10)))
        path = next((trace / "sdk").glob(f"{i:04d}-*.response.sse"))
        return httpx.Response(200, content=path.read_bytes())

    run_offline(question, directory, 30, recorded, model)
    export(directory)
    index = directory / "index.html"
    index.write_text(
        index.read_text().replace("</style>", f"</style><p>Offline Q1 · {mode}</p>", 1)
    )
    events = json.loads((directory / (directory.name + ".json")).read_text())["diagnosis_trace"]
    calls = [e for e in events if e["kind"] == "action"]
    writes = [e for e in calls if e["name"] == "record_topology"]
    print(
        mode,
        len(requests),
        sum(matched),
        [e.get("reason_code") or e["feedback"]["status"] for e in writes],
    )
    assert len(requests) == 30 and len(matched) == 19
    assert len(writes) == 8
    assert sum(e["name"] == "read_evidence" for e in calls) == (0 if mode == "no-read" else 2)
    with SQLiteDomainStore(directory / "state.sqlite3", read_only=True).transaction(
        write=False
    ) as tx:
        (case,) = tx.case_ids()
        scoping = received_content(tx, case, "A1")
        gda = received_content(tx, case, "A2")
        refs = {f"E{i}" for i in range(1, 25)}
        assert not any(gda(ref) for ref in refs)
        assert {ref for ref in refs if not scoping(ref)} == (
            {"E2"} if mode == "truncated" else set()
        )
    if mode == "truncated":
        failure = requests[17]["messages"][-1]["content"][0]["content"][0]["text"]
        assert "Missing: E1, E2" in failure and "read_evidence" in failure
        assert "Missing: E2" in str(requests[21]["messages"][-1])
    else:
        assert all(e["feedback"]["status"] in ("UPDATED", "UNCHANGED") for e in writes)
    assert any(e["name"] == "handoff" and e["outcome"] == "ACCEPTED" for e in calls)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("question", type=Path)
    parser.add_argument("--mode", choices=["original", "no-read", "truncated"], default="original")
    replay(**vars(parser.parse_args()))
