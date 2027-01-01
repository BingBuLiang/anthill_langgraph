"""Q81 replay using the T1 event join and immutable command/capture checks."""

import asyncio
import csv
import json
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.ctbench.session import capture_commands
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.bash import Worker
from anthill.host.workspace import Workspace
from anthill.network.reads import READ_CLI


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def check(workspace, source):
    for folder in (workspace.root, source):
        hashes = {p: sha256((folder / p).read_bytes()).hexdigest() for p in workspace.files}
        assert (
            len(hashes) == 2741
            and digest(hashes) == "30433e2ce8462d8cb397621275f255360299a78f77357130a12fe2c52d8a34d2"
        )


async def replay(source, archive=None, reference=None):
    workspace = Workspace("offline")
    catalog = capture_commands(source)
    task = TaskContract(
        question="offline",
        goal=DiagnosisGoal.single_symptom("offline"),
        readable_devices=frozenset(catalog),
        allowed_operations=frozenset([READ_CLI]),
    )
    workspace.populate(
        SimpleNamespace(
            capture_root=source,
            question_number=81,
            command_catalog=catalog,
            raw_outputs=RawOutputStore,
        ),
        task,
    )
    check(workspace, source)
    print(len(catalog), len(workspace.files), workspace.version)
    if not archive:
        return
    events = [
        json.loads(line)
        for line in subprocess.check_output(
            ["zstd", "-dqc", archive / "session.v4.jsonl.zstd"]
        ).splitlines()
    ]

    def of(kind):
        return [x["data"] for x in events if x["type"] == kind]

    calls = of("tool/call")
    expected = {
        x["message"]["toolCallId"]: x["message"]["content"][0]["text"] for x in of("tool/result")
    }
    codes = {x["toolCall"]["callId"]: int(x["detail"].split(": ")[1]) for x in of("job/settled")}
    commands = [json.loads(x["arguments"])["command"] for x in calls]
    assert digest(commands) == "689774ef7d252751bc56dc74419c58785232c88dba79c04045e949d59b852e3e"
    with reference.open() as f:
        t1 = list(csv.DictReader(f))
    assert len(t1) == len(expected) == len(codes) == len(commands) == 125
    worker = Worker(workspace)
    start = time.perf_counter()
    try:
        print(await worker.start(), "startup_ms", 1000 * (time.perf_counter() - start))
        for i, (call, cmd, old) in enumerate(zip(calls, commands, t1, strict=True), 1):
            cid = call["callId"]
            r = await worker.run(cmd)
            text = r.pop("output")
            assert old["original_hash"] == sha256(expected[cid].encode()).hexdigest()
            print(
                json.dumps(
                    dict(
                        i=i,
                        exit=r["exit_code"],
                        code=r["exit_code"] == codes[cid],
                        exact=text == expected[cid],
                        stdout=r["stdout"] == old["stdout"],
                        stderr=r["stderr"] == old["stderr"],
                        unordered=sorted(text.splitlines()) == sorted(expected[cid].splitlines()),
                        whitespace_order=sorted(line.strip() for line in text.splitlines())
                        == sorted(line.strip() for line in expected[cid].splitlines()),
                        truncated=r["truncated"],
                        timeout=r["timed_out"],
                        aborted=r["aborted"],
                        chars=len(text),
                        ms=r["duration_ms"],
                    )
                )
            )
    finally:
        await worker.close()
        check(workspace, source)
        workspace.temp.cleanup()


if __name__ == "__main__":
    asyncio.run(replay(*map(Path, sys.argv[1:])))
