"""Actual Host/SDK requests, synthetic observations, no provider traffic."""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import RecordedInventory
from test_diagnostic_ledger import actions, handoff
from test_evidence_lifecycle import check_pairs
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_bash_purpose_is_required_but_not_part_of_identity():
    from pydantic import ValidationError

    from anthill.context.feedback import action_identity
    from anthill.host.bash import BashInput

    for args in ({}, {"purpose": ""}, {"purpose": "  "}, {"purpose": 1}):
        with pytest.raises(ValidationError):
            BashInput(command="pwd", **args)

    def identity(purpose, command="pwd", timeout_ms=30000):
        args = BashInput(purpose=purpose, command=command, timeout_ms=timeout_ms)
        fn = {"name": "bash", "arguments": args.model_dump_json()}
        return action_identity({"function": fn})[0]

    assert identity("check location") == identity("verify working directory")
    assert identity("check location") != identity("check location", "ls")
    assert identity("check location") != identity("check location", timeout_ms=100)


def bash(command):
    return "bash", dict(purpose="Check the authorized workspace.", command=command)


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
async def test_private_workspace_mounts():
    from types import SimpleNamespace

    from anthill.host.shared_files import SharedFiles
    from anthill.host.workspace import case_workspace

    initial = [SimpleNamespace(task=SimpleNamespace(readable_devices={"A"}))]
    limits = {"workspace": {"workspace_enabled": True, "workspace_scope": "authorized_snapshot"}}
    previous = os.umask(0o077)
    try:
        async with case_workspace(None, CASE, None, limits, initial) as workspace:
            worker = workspace.agent("A1")
            workspace._publish("A/output.txt", None, b"marker\n")
            evidence = SharedFiles(workspace.base / "evidence")
            evidence.publish("evidence.json", b"{}")
            evidence.attach(worker.topology.parent / "evidence")
            await worker.start()
            assert workspace.base.stat().st_mode & 0o777 == 0o700
            assert worker.topology.parent.stat().st_mode & 0o777 == 0o700
            for path in (workspace.root, workspace.base / "inventory", workspace.base / "skills",
                         worker.topology, worker.topology.parent / "evidence"):
                assert path.stat().st_mode & 0o007 == 0o005, path
            for name in ("inventory/devices.json", "skills/catalog.json"):
                assert (workspace.base / name).stat().st_mode & 0o007 == 0o004
            result = await worker.run(
                "cat A/output.txt && cat ../inventory/devices.json ../skills/catalog.json "
                "../evidence/evidence.json >/dev/null && test ! -w ."
            )
            assert result["exit_code"] == 0 and result["output"] == "marker\n", result
    finally:
        os.umask(previous)


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
async def test_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHILL_WORKSPACE_ENABLED", "true")
    monkeypatch.setenv("ANTHILL_BASH_ENABLED", "true")
    store = SQLiteDomainStore(tmp_path / "loop.db")
    captures = {d: {"ip addr": f"{d} test\r\nlink DOWN\nthird line\n"} for d in ("LEFT", "RIGHT")}
    for d in captures:
        folder = tmp_path / "2" / d
        folder.mkdir(parents=True)
        (folder / "ip_addr.txt").write_bytes(captures[d]["ip addr"].encode())
    env = CTBenchEnvironment.from_captures(RecordedInventory(captures), 2, tmp_path / "2")
    wires = []
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        wire = wires[-1]
        check_pairs(wire["messages"])
        assert "observation_summary" not in ctx["projection"]
        assert "bash" in [t["function"]["name"] for t in wire["tools"]]
        if n <= 2 and (dest := os.getenv("SDK_SAMPLES")):
            Path(dest, f"{role}-{n}.json").write_text(
                json.dumps(wire, ensure_ascii=False, indent=2)
            )
        feedback = ctx["projection"]["feedback"]
        assert "privatemarker" not in json.dumps(wire)
        if n == 2:
            assert feedback[0]["status"] == "COMPLETED"
            assert feedback[0]["exit_code"] == 0
        if role == SCOPING:
            if n == 1:
                return [
                    bash(
                        "ls; echo scope >/workspace/work/same; "
                        "echo private''marker >/workspace/work/notes"
                    )
                ]
            if n == 2:
                return [
                    record_nodes(
                        ["task:question"],
                        dict(id="LEFT", type="device"),
                        dict(id="RIGHT", type="device"),
                        basis="unresolved",
                        note="Check adjacent devices.",
                        relations=[dict(source="LEFT", relation="connected_to", target="RIGHT")],
                    )
                ]
            if n == 3:
                return [handoff("LEFT", "RIGHT")]
            if n == 4:
                return [bash("cat /workspace/work/same")]
            return [("report", dict(request_id=ctx["inbound"][0], reason="Scope unchanged.")), WAIT]
        if role == GDA:
            if n == 1:
                return [
                    bash(
                        "test ! -f /workspace/work/same && echo general >/workspace/work/same; "
                        "grep -rn DOWN ."
                    )
                ]
            if n == 2:
                return [
                    (
                        "record_evidence",
                        dict(
                            path="LEFT/ip_addr.txt",
                            line_ranges=[[1, 1], [2, 2]],
                            purpose="Verify state.",
                        ),
                    )
                ]
            if n == 3:
                return [("read_evidence", dict(evidence_id="E2"))]
            if n == 4:
                return [
                    (
                        "update_hypothesis",
                        dict(
                            hypotheses=[
                                dict(mechanism="Link state blocks delivery.", sources=["E2"])
                            ]
                        ),
                    )
                ]
            if n in (5, 7):
                return [("request", dict(receiver=HVA, hypothesis="H1")), WAIT]
            if n == 6:
                return [
                    (
                        "update_hypothesis",
                        dict(
                            hypotheses=[
                                dict(ref="H1@1", mechanism="Local link state blocks transmission.")
                            ]
                        ),
                    )
                ]
            if n == 8:
                return [bash("cat /workspace/work/same")]
            if n == 9:
                return [("request", dict(receiver=SCOPING, instruction="Check scope.")), WAIT]
            if n == 10:
                return [
                    (
                        "save_diagnosis",
                        dict(
                            kind="PARTIAL",
                            summary="Link reported down.",
                            sources=["E2"],
                            unresolved=["Cause unknown."],
                        ),
                    )
                ]
            if n == 11:
                return [
                    (
                        "finish_diagnosis",
                        dict(
                            results=["R1"],
                            reason="INSUFFICIENT_EVIDENCE",
                            unresolved=["Cause unknown."],
                        ),
                    )
                ]
            return [WAIT]
        assert role == HVA
        if n == 1:
            return [
                bash(
                    "test ! -f /workspace/work/same && echo verifier >/workspace/work/same; "
                    "sed -n '2p' LEFT/ip_addr.txt"
                )
            ]
        if n == 2:
            return [("read_evidence", dict(evidence_id="E2"))]
        if n == 3:
            return [
                (
                    "update_claim",
                    dict(claims=[dict(statement="The link is reported down.", sources=["E2"])]),
                )
            ]
        if n == 5:
            return [bash("cat /workspace/work/same")]
        if n == 6:
            return [("read_evidence", dict(evidence_id="E2"))]
        if n == 7:
            return [
                (
                    "update_claim",
                    dict(claims=[dict(statement="Link status is down.", sources=["E2"])]),
                )
            ]
        assert n in (4, 8)
        return [
            (
                "report",
                dict(
                    request_id=ctx["inbound"][0],
                    references=["C1" if n == 4 else "C2"],
                    coverage="PARTIAL",
                    verdict="SUPPORTED",
                    reason="State only.",
                ),
            ),
            WAIT,
        ]

    await diagnose(
        store,
        monkeypatch,
        respond,
        root=SCOPING,
        question="LEFT cannot reach RIGHT.",
        environment=env,
        submitted=wires,
        topology_mode="disabled",
    )
    assert actions(store, "finish_diagnosis")[0]["feedback"]["status"] == "ACCEPTED"
    assert all(e["outcome"] == "ACCEPTED" for e in actions(store, "report"))
    assert len({e["actor"] for e in actions(store, "bash")}) == 3
    assert actions(store, "save_diagnosis")[0]["feedback"]["status"] == "SAVED"
    assert len(actions(store, "report")) == 3
    assert [r["feedback"]["output"] for r in actions(store, "bash")][-3:] == [
        "verifier\n",
        "general\n",
        "scope\n",
    ]


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
@pytest.mark.parametrize("number", [81, 37])
@pytest.mark.parametrize("group", ["D", "C", "B", "A"])
async def test_matrix(tmp_path, monkeypatch, number, group):
    import test_runtime_evaluation as runtime
    from test_ca_a_structural_discovery import read

    from anthill.ctbench.case import CTBenchCase
    from anthill.ctbench.client import HTTPReply
    from anthill.infrastructure.agent_trajectory import export_agent_trajectory

    if number == 81 and not os.getenv("Q81"):
        pytest.skip("provide Q81 capture directory")
    root = Path(os.environ["Q81"]) if number == 81 else Path("CTBench_question/37")
    case = CTBenchCase.load(
        root.parent / ("q81.json" if number == 81 else "q37_full_question_information.json")
    )
    device = "Site2-Leaf-S-01-B" if number == 81 else "Core_SW_01"
    cmd = "display ip interface brief"
    file = cmd.replace(" ", "_") + ".txt"
    text = (root / device / file).read_bytes().decode()

    class Replay:
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = dict(status="ok")
            elif path.endswith("get_devices_list"):
                names = [
                    p.name
                    for p in root.iterdir()
                    if p.is_dir() and p.name.upper() in env.command_catalog
                ]
                body = dict(
                    status="success", question_id=number, devices=names, device_count=len(names)
                )
            else:
                assert payload["command"] == cmd and payload["device_name"] == device
                body = dict(status="success", device_name=device, command_executed=cmd, result=text)
            return HTTPReply(200, json.dumps(body).encode())

    env = CTBenchEnvironment.from_captures(Replay(), number, root)
    for key, val in dict(
        WORKSPACE_ENABLED=group != "A",
        BASH_ENABLED=group != "A",
        WORKSPACE_SCOPE="collected" if group == "B" else "authorized_snapshot",
        OBSERVATION_BODY_PROJECTION=group != "D",
        OBSERVATION_SUMMARY_PROJECTION=group != "D",
    ).items():
        monkeypatch.setenv("ANTHILL_" + key, str(val))
    import httpx

    sizes = []
    transport = httpx.MockTransport.handle_async_request

    async def capture(self, req):
        body = await req.aread()
        if "capability" in json.loads(json.loads(body)["messages"][-1]["content"]):
            sizes.append(len(body))
        return await transport(self, req)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", capture)
    model = runtime.OpenAIStructuredModel

    def backend(*args, **kwargs):
        kwargs.update(
            context_limit_tokens=1000000, max_output_tokens=6000, provider_input_token_count=None
        )
        return model(*args, **kwargs)

    monkeypatch.setattr(runtime, "OpenAIStructuredModel", backend)
    store = SQLiteDomainStore(tmp_path / "matrix.db")
    wires = []

    def respond(ctx):
        check_pairs(wires[-1]["messages"])
        n = len(wires)
        if n == 1:
            return [read(cmd, device.upper())]
        if n == 2:
            return (
                [("list_commands", dict(device=device.upper()))]
                if group == "A"
                else [bash("find . -type f | wc -l; grep -rli 'interface' . | wc -l")]
            )
        if n == 3:
            return [("update_hypothesis", dict(hypotheses=[dict(mechanism="Check link state.")]))]
        if n == 4:
            return [("save_diagnosis", dict(kind="ABSTAIN", reason="Incomplete investigation."))]
        return [("finish_diagnosis", dict(results=["R1"]))]

    await diagnose(
        store,
        monkeypatch,
        respond,
        environment=env,
        submitted=wires,
        question=case.question,
        topology_mode="disabled",
    )
    assert len(wires) == 5
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
    path = export_agent_trajectory(tmp_path, CASE, journal, db_path=store.path)
    rows = json.loads(path.read_text())["events"]
    investigations = [r["investigation"] for r in rows if "investigation" in r]
    assert [r["tool"] for r in investigations] == (
        ["read_cli"] if group == "A" else ["read_cli", "bash"]
    )
    assert investigations[0]["purpose"] == read(cmd)[1]["purpose"]
    assert investigations[0]["command"] == cmd
    for row in investigations:
        assert row["result"] == actions(store, row["tool"])[0]["feedback"]

    def encode(v):
        return json.dumps(v, separators=(",", ":"), ensure_ascii=False).encode()

    def tokens(v):
        return (len(encode(v)) + 2) // 3 if v else 0

    for n, wire in enumerate(wires, 1):
        history = [m for m in wire["messages"] if m["role"] in ("assistant", "tool")]
        projection = json.loads(wire["messages"][-1]["content"])["projection"]
        summary = projection.get("observation_summary")
        assert group != "D" or not summary
        tool = [json.loads(m["content"]) for m in history if m["role"] == "tool"]
        results = [r for r in tool if "snapshot_id" in r]
        if n == 3 and group != "A":
            count = int(results[0]["output"].splitlines()[0])
            assert count == (1 if group == "B" else sum(map(len, env.command_catalog.values())))
        assert sizes[n - 1] == len(encode(wire)) < 2000000
        assert "display_current-configuration.txt" not in str(projection)
        if n == 4:
            assert "H1" in str(projection["cognition"])

        def texts(item):
            if isinstance(item, dict):
                for k, v in item.items():
                    if k == "text" and isinstance(v, str):
                        yield v
                    else:
                        yield from texts(v)
            if isinstance(item, list):
                for child in item:
                    yield from texts(child)

        bodies = list(
            texts([tool, projection.get("observation_bodies"), projection.get("resident_material")])
        )
        duplicates = len(bodies) - len(set(bodies))
        assert not duplicates
        if n == 2:
            assert bodies == [text]
        if group == "D" and n > 2:
            assert not bodies
        assert wire["max_tokens"] == 6000 and wire["temperature"] == 0
        print(
            "METRIC",
            number,
            group,
            n,
            len(encode(wire)),
            tokens(wire),
            tokens(summary),
            sum(map(tokens, bodies)),
            tokens(results),
            tokens(projection.get("cognition")),
            tokens(projection.get("topology")),
            tokens(history),
            len(bodies),
            duplicates,
        )


def test_settings_and_role_menu():
    from anthill.agents.registry import AgentRoleRegistry
    from anthill.agents.workspace import WorkspaceConfig

    for env in (
        {"BASH_ENABLED": "true"},
        {"WORKSPACE_SCOPE": "all"},
        {"BASH_ISOLATION": "none"},
        {"BASH_TIMEOUT_SECONDS": "121"},
        {"OBSERVATION_BODY_PROJECTION": "invalid"},
        {"BASH_EXECUTOR": "shell"},
    ):
        with pytest.raises(ValueError):
            WorkspaceConfig.load({"ANTHILL_" + k: v for k, v in env.items()})
    options = WorkspaceConfig.load(
        {
            "ANTHILL_WORKSPACE_ENABLED": "true",
            "ANTHILL_BASH_ENABLED": "true",
            "ANTHILL_LEGACY_SEARCH_TOOLS_ENABLED": "false",
        }
    )
    assert not options.observation_body_projection and not options.observation_summary_projection
    roles = AgentRoleRegistry.from_package(workspace=options)
    for key in (GDA, HVA, SCOPING):
        assert "bash" not in AgentRoleRegistry.from_package().get(key).tool_tags
        assert "bash" in roles.get(key).tool_tags
        assert not {"search_observations", "search_evidence"} & set(roles.get(key).tool_tags)


def test_workspace_evidence_examples_use_original_paths():
    from anthill.evidence.tools import RecordEvidenceTool, WorkspaceEvidenceTool

    examples = [
        json.loads(line.split(": ", 1)[1])
        for line in WorkspaceEvidenceTool.description.splitlines()
        if "excerpt" in line and ": {" in line
    ]
    assert [len(example["line_ranges"]) for example in examples] == [1, 2]
    for example in examples:
        assert set(example) == {"path", "line_ranges"}
        assert WorkspaceEvidenceTool.input_model.model_validate(example).path.startswith("DEVICE/")
    assert "observation_id" in WorkspaceEvidenceTool.description
    assert "snapshot_id" in WorkspaceEvidenceTool.description
    assert '"observation_id":"O7"' in RecordEvidenceTool.description


def test_dynamic_evidence(tmp_path):
    from types import SimpleNamespace

    from anthill.evidence.observations import ObservationStatus
    from anthill.evidence.tools import EvidenceAccess, WorkspaceEvidenceTool
    from anthill.host.workspace import Workspace
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "changes.db")
    record, _, _, actor, _ = archive_case(store, CASE)
    workspace = Workspace(CASE)
    tool = WorkspaceEvidenceTool(workspace)
    old = record(data=b"alpha\r\n beta \nlast", command="ip addr")

    def call(**kwargs):
        with store.transaction() as tx:
            access = EvidenceAccess(tx, CASE, actor, visible=None, enabled=True)
            feedback = tool.execute(
                dict(line_ranges=[[1, 2], [3, 3]]) | kwargs, SimpleNamespace(evidence=access)
            )
            return feedback[0] if isinstance(feedback, tuple) else feedback

    with store.transaction(write=False) as tx:
        workspace.sync(tx)
    path = "CE/ip_addr.txt"
    version = workspace.version
    args = dict(path=path, snapshot_id=version)
    assert (workspace.root / path).read_bytes() == b"alpha\r\n beta \nlast"
    for invalid in (
        "../work/test",
        "/etc/passwd",
        "CE/../CE/ip_addr.txt",
        "DENIED/ip_addr.txt",
        "/workspace/work/result",
        "CE/diff.txt",
    ):
        assert call(path=invalid, snapshot_id=version).status == "FAILED"
    assert call(**args, line_ranges=[[1, 2], [0, 8], [4, 4]]).status == "FAILED"
    assert call(**args, observation_id="O1").status == "FAILED"
    assert call(**args, text="invented").status == "FAILED"
    assert call(path=path).status == "FAILED"
    with store.transaction(write=False) as tx:
        assert tx.span(CASE, "E1") is None
    first = call(**args)
    assert first.status == "RECORDED" and len(first.evidence_refs) == 2
    assert call(**args).status == "UNCHANGED"
    assert call(observation_id="O1").evidence_refs == first.evidence_refs
    failed = record("O2", data=b"error", command="ip addr", committed=False)
    with store.transaction() as tx:
        tx.append_observation(failed.model_copy(update={"status": ObservationStatus.FAILED}))
    assert call(**args).status == "UNCHANGED"
    record("O3", data=b"changed\nnew\nlast", command="ip addr")
    assert "conflict" in call(**args).message
    assert (workspace.root / path).read_bytes() == b"changed\nnew\nlast"
    assert call(path=path, snapshot_id=workspace.version).status == "RECORDED"
    with store.transaction(write=False) as tx:
        assert tx.span(CASE, "E1").observation_id == "O1"
        assert tx.span(CASE, "E3").observation_id == "O3"
        ref = old.outputs[0]
        assert (
            tx.raw_outputs(CASE).read_capture(
                ref.digest, ref.captured_bytes, account=lambda _: None
            )
            == b"alpha\r\n beta \nlast"
        )
    workspace.temp.cleanup()


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
async def test_repeated_output(tmp_path, monkeypatch):
    from test_ca_a_structural_discovery import run_captures

    for name in ("WORKSPACE_ENABLED", "BASH_ENABLED"):
        monkeypatch.setenv("ANTHILL_" + name, "true")
    monkeypatch.setenv("ANTHILL_WORKSPACE_SCOPE", "collected")
    store = SQLiteDomainStore(tmp_path / "idle.db")
    wires = []

    def respond(ctx):
        n = len(wires)
        assert n < 24
        if n == 1:
            return [bash("printf FIRST_ONLY")]
        if n == 2:
            return [bash("grep absent /dev/null")]
        if n == 3:
            return [bash("true")]
        if n == 4:
            return [("bash", {"purpose": "Check timeout", "command": "sleep 2", "timeout_ms": 100})]
        if n >= 9:
            assert "FIRST_ONLY" not in json.dumps(wires[-1])
        return [bash(f"printf constant # {n}")]

    await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": "test"}},
        submitted=wires,
        pos_wink="assist",
    )
    events = actions(store, "bash")
    assert (
        events[1]["feedback"]["exit_code"] == 1 and events[1]["feedback"]["status"] == "COMPLETED"
    )
    assert not events[2]["runtime_facts"]["nonempty"]
    assert events[3]["feedback"]["timed_out"]
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE)
        assert tx.diagnosis_events(CASE)[-1]["kind"] == "stopped"
        assert max(e.get("no_progress_rounds", 0) for e in tx.diagnosis_events(CASE)) >= 5


async def test_static_authority_and_reuse(tmp_path, monkeypatch):
    from test_ca_a_structural_discovery import read

    from anthill.host.policy import default_read_policy

    monkeypatch.setenv("ANTHILL_WORKSPACE_ENABLED", "true")
    store = SQLiteDomainStore(tmp_path / "static.db")
    captures = {d: {"ip addr": "alpha\r\n beta \nlast"} for d in ("EXAMPLE", "DENIED")}
    for d in captures:
        folder = tmp_path / "2" / d
        folder.mkdir(parents=True)
        (folder / "ip_addr.txt").write_bytes(captures[d]["ip addr"].encode())
        (folder / "answer.txt").write_text("not authorized")
    replay = RecordedInventory(captures)
    env = CTBenchEnvironment.from_captures(replay, 2, tmp_path / "2")

    def select(path):
        return "record_evidence", dict(path=path, line_ranges=[[1, 2]])

    rec = select("EXAMPLE/ip_addr.txt")
    steps = [
        [select("DENIED/ip_addr.txt"), select("EXAMPLE/answer.txt"), select("../work/script.py")],
        [rec],
        [rec, ("record_evidence", dict(observation_id="O1", line_ranges=[[1, 2]]))],
        [read("ip addr")],
        [("read_evidence", dict(evidence_id="E1"))],
        [("save_diagnosis", dict(kind="ABSTAIN", reason="Unknown cause."))],
        [("finish_diagnosis", dict(results=["R1"]))],
    ]
    wires = []

    def respond(ctx):
        return steps[len(wires) - 1]

    await diagnose(
        store,
        monkeypatch,
        respond,
        environment=env,
        submitted=wires,
        host_policy=default_read_policy(deployed_devices=["EXAMPLE"]),
        topology_mode="disabled",
    )
    assert not replay.reads
    events = actions(store, "record_evidence")
    assert [e["feedback"]["status"] for e in events] == ["FAILED"] * 3 + [
        "RECORDED",
        "UNCHANGED",
        "UNCHANGED",
    ]
    assert actions(store, "read_cli")[0]["feedback"]["observation_id"] == "O1"
    assert actions(store, "read_evidence")[0]["feedback"]["text"] == "alpha\r\n beta \n"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1 and not tx.span(CASE, "E2")
