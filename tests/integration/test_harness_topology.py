"""Offline DSH domain callbacks with real case, archive and ledger transactions."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from test_ca_a_structural_discovery import RecordedInventory, query, read
from test_runtime_evaluation import CASE, GDA, HVA
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.workspace import WorkspaceConfig
from anthill.ctbench.session import CTBenchEnvironment, CTBenchSession
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.entrypoints.input import StartDiagnosisCommand
from anthill.host.budget import BudgetResource
from anthill.host.grounding import received_content
from anthill.host.history import material_delivered
from anthill.host.policy import HostPolicy
from anthill.host.topology_view import TopologyView
from anthill.infrastructure.agent_backends.harness import HarnessBackend
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import READ_CLI

VRRP = "display vrrp verbose"
MASTER = "Vlanif20 | Virtual Router 1\nState : Master\nVirtual IP : 192.0.2.1\n"


class Offline(HarnessBackend):
    def __init__(self, directory, actions):
        self.workspace_dir = directory
        self.actions = actions

    async def invoke_interpretation(self, instructions, report, schema, *, max_tokens, feedback=None):
        self.interpreted = True
        return schema(symptoms=[report], object_hints=["Vlanif20", "EXAMPLE"]), 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    async def run_session(self, tools, prompt, charge):
        assert tools.hooks["project"] is None
        assert "recall_context" not in tools.menu
        content = [dict(type="text", text=prompt)]
        actions = self.actions[tools.role] if isinstance(self.actions, dict) else self.actions
        task = json.loads(prompt)
        assert "/workspace/evidence/evidence.json" in task["evidence_index"]
        assert "evidence_index.json" in task["evidence_index"]
        assert ("cognition_files" in task) == (tools.role != SCOPING)
        if tools.role == GDA:
            assert task["question"] == "Vlanif20 is unreachable from EXAMPLE."
            assert "question_file" not in task
        if tools.role in (SCOPING, HVA):
            assert "question" not in task
            assert "/workspace/topology/question.txt" in task["question_file"]
            folder = tools.hooks["workspace"].agent(tools.actor).topology
            assert (folder / "question.txt").read_text() == "Vlanif20 is unreachable from EXAMPLE."
        if tools.role == SCOPING:
            assert "Hand off confirmed IDs immediately" in task["assignment"]
            assert "specific physical gap" in task["assignment"]
            assert "as soon as GDA can start" in tools.menu["handoff"]["description"]
        if "topology_files" in tools.hooks:
            assert "functional.md" in task["topology_files"]
            assert ("update_logical_topology" in tools.menu) == (tools.role in {GDA, HVA})
            assert ("record_topology" in tools.menu) == (tools.role == SCOPING)
            assert ("correct_topology" in tools.menu) == (tools.role == SCOPING)
            if tools.role == GDA:
                assert task["diagnostic_ledger"] == "/workspace/ledger/ledger.json"
        else:
            assert "update_logical_topology" not in tools.menu
            assert "diagnostic_ledger" not in task
        for i, (name, args) in enumerate(actions):
            if callable(args):
                args = args()
            uid = f"call{i}"
            wire = json.dumps(dict(messages=[dict(role="user", content=content)]))
            result = await tools.invoke([(name, args, uid)], 0, wire.encode())
            if tools.yielded:
                assert result["outcome"] == "ACCEPTED", result
                return
            assert result["status"] not in {"FAILED", "REJECTED"}, result
            content = [
                dict(
                    type="tool_result",
                    tool_use_id=uid,
                    content=[dict(type="text", text=json.dumps(result, ensure_ascii=False))],
                )
            ]
        raise TimeoutError  # Stop at the end of the scripted responses.


async def run(tmp_path, captures, actions, *, live=False, mode="adaptive", root=GDA,
              pos_wink="off"):
    client = RecordedInventory(captures)
    for device, commands in captures.items():
        folder = tmp_path / "2" / device
        folder.mkdir(parents=True)
        for command, text in commands.items():
            (folder / (command.replace(" ", "_") + ".txt")).write_text(text)
    env = CTBenchEnvironment.from_captures(client, 2, tmp_path / "2")
    store = SQLiteDomainStore(tmp_path / "case.db")
    config = WorkspaceConfig(
        workspace_enabled=True,
        bash_enabled=True,
        workspace_scope="collected" if live else "authorized_snapshot",
    )
    model = Offline(tmp_path / "work", actions)

    def load_roles():
        assert model.interpreted
        return AgentRoleRegistry.from_package(workspace=config)

    app = VerificationCaseApplication(
        environment=env,
        domain_store=store,
        root=root,
        workspace=config,
        topology_mode=mode,
        pos_wink=pos_wink,
        allow_model_raw_output=True,
        host_policy=HostPolicy(
            readable_devices=frozenset(captures) - {"DENIED"},
            allowed_operations=frozenset({READ_CLI}),
        ),
        model_factory=lambda *_: model, roles_factory=load_roles,
    )
    await app.start(
        StartDiagnosisCommand(case_id=CASE, question="Vlanif20 is unreachable from EXAMPLE.")
    )
    return store, client.reads


@pytest.mark.parametrize("mode", ["adaptive", "disabled"])
async def test_workspace_topology(tmp_path, mode):
    captures = {d: {VRRP: MASTER} for d in ("EXAMPLE", "OTHER", "OUTSIDE", "DENIED")}
    captures["EXAMPLE"]["display arp"] = ""
    for commands in captures.values():
        commands["display ip routing-table"] = "192.0.2.1/32 Direct 0 0 D 192.0.2.1 Vlanif20\n"
    updates = [dict(device=d, status="PENDING") for d in ("EXAMPLE", "OTHER")]
    store, reads = await run(
        tmp_path, captures, [("update_ledger", dict(updates=updates))], mode=mode
    )
    assert not reads
    with store.transaction() as tx:
        assert tx.budget(CASE)[1].used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not tx.topology(CASE).nodes
        view = TopologyView().select(tx, CASE)
        folder = tmp_path / "work/topology"
        if mode == "disabled":
            assert not folder.exists()
            assert not view.outputs
            return
        assert {o.device for o in view.outputs} == {"EXAMPLE", "OTHER", "OUTSIDE"}
        assert all("DENIED" not in f.read_text() for f in folder.iterdir())
        assert json.loads((folder / "l2.json").read_text())["vlans"] == {"20": []}
        l3 = json.loads((folder / "l3.json").read_text())
        assert len(l3["routes"]) == 3
        assert len(l3["vrrp_lookups"]["192.0.2.1"]) == 3
        assert view.gaps == 1
        assert len(view.outputs) == 6
        events = tx.diagnosis_events(CASE)
        (expanded,) = [e for e in events if e["kind"] == "topology_expanded"]
        assert expanded["vlan_edges"] == {"20": 0}
        assert expanded["functional_edges"] == 3
        rows = tx.ledger_entries(CASE, "T0")
        assert {r["device"] for r in rows} == {"EXAMPLE", "OTHER"}
        (question,) = [r for r in rows if r.get("feature") == "VRRP" and r.get("question")]
        assert len(question["observation_refs"]) == 2
        lookups = [r for r in rows if r["feature"] == "L3" and "question" in r]
        assert len(lookups) == 2
        assert all("ambiguous_owner" in r["context"] for r in lookups)
        assert all(len(r["observation_refs"]) == 3 for r in lookups)
        text = (tmp_path / "work/A1/topology/ledger.json").read_text()
        expected = [lookups[0], question, lookups[1]]
        expected += [row for row in rows if row not in expected]
        assert json.loads(text) == expected
        assert [json.loads(line.removesuffix(",")) for line in text.splitlines()[1:-1]] == expected


async def test_ledger_reorders_after_hypothesis_without_changing_storage(tmp_path):
    captures = {d: {"display version": "version\n"} for d in ("EXAMPLE", "OTHER")}
    actions = [
        ("update_ledger", dict(updates=[dict(device=d, status="PENDING") for d in captures])),
        ("update_hypothesis", dict(hypotheses=[
            dict(mechanism="A route on OTHER may discard replies.", fault_targets=["OTHER"])
        ])),
    ]
    store, _ = await run(tmp_path, captures, actions)
    with store.transaction(write=False) as tx:
        rows = tx.ledger_entries(CASE, "T0")
    assert [row["device"] for row in rows] == ["EXAMPLE", "OTHER"]
    assert json.loads((tmp_path / "work/A1/ledger/ledger.json").read_text()) == rows[::-1]


async def test_live_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(CTBenchSession, "supports_refresh", True, raising=False)
    original = CTBenchSession.read

    async def refresh(self, request):
        if self.client.reads:
            self.client.commands["EXAMPLE"][VRRP] = MASTER.replace("Master", "Backup")
        return await original(self, request)

    monkeypatch.setattr(CTBenchSession, "read", refresh)
    captures = {"EXAMPLE": {VRRP: MASTER}}
    lookup = query(layer="functional")
    record = ("record_evidence", dict(observation_id="O1", line_ranges=[[1, 2]]))
    store, reads = await run(
        tmp_path, captures, [read(VRRP), record, lookup, read(VRRP), lookup], live=True
    )
    evidence = json.loads((tmp_path / "work/evidence/evidence.json").read_text())["evidence"]
    assert evidence["E1"]["text"] == "".join(MASTER.splitlines(keepends=True)[:2])
    assert evidence["E1"]["observation_id"] == "O1" and evidence["E1"]["path"] is None
    assert len(reads) == 2
    with store.transaction() as tx:
        pages = [
            e["feedback"]["derived"]
            for e in tx.diagnosis_events(CASE)
            if e.get("name") == "query_topology"
        ]
        assert len(pages) == 2 and pages[0]["snapshot"] != pages[1]["snapshot"]
        assert [p["captures"] for p in pages] == [1, 1]
        assert [p["rows"][0]["state"] for p in pages] == ["Master", "Backup"]
        folder = tmp_path / "work/topology"
        index = json.loads((folder / "observation_index.json").read_text())
        assert index["observations"]["O1"]["path"] is None
        path = index["observations"]["O2"]["path"]
        assert "Backup" in (tmp_path / "work/observations" / path).read_text()
        for name in ("functional", "l2", "l3"):
            data = json.loads((folder / f"{name}.json").read_text())
            assert data["snapshot"] == pages[1]["snapshot"]
        markdown = (folder / "functional.md").read_text()
        warning = markdown.split("## VRRP")[0]
        assert "解析范围有限" in warning and "也可能遗漏" in warning
        assert "不能证明" in warning and "核对原始配置和运行回显" in warning
        assert "Backup" in markdown and "Master" not in markdown and "O2:1-3" in markdown
        assert len(tx.observations(CASE)) == 2
        assert TopologyView().select(tx, CASE).outputs[0].observation_id == "O2"
        raw = tx.observation(CASE, "O2").outputs[0]
        blob = tx.raw_outputs(CASE).case_directory() / "sha256" / raw.digest[:2] / raw.digest
        blob.write_bytes(b"x" * raw.captured_bytes)
        invalid = TopologyView().select(tx, CASE)
        assert not invalid.outputs and invalid.gaps == 1
        tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="new")
        assert not TopologyView().select(tx, CASE).outputs


async def test_case_files_shared_across_handoff_and_verification(tmp_path):
    actions = {
        SCOPING: [
            record_nodes(
                ["task:question"],
                dict(id="EXAMPLE", type="device"),
                basis="unresolved",
                note="Check physical attachment.",
            ),
            ("handoff", dict(receiver=GDA, references=["EXAMPLE"])),
        ],
        GDA: [
            ("record_evidence", dict(path="EXAMPLE/display_version.txt", line_ranges=[[1, 1]])),
            ("read_evidence", dict(evidence_id="E1")),
            (
                "update_hypothesis",
                dict(
                    hypotheses=[
                        dict(mechanism="An interface fault may break reachability.", sources=["E1"])
                    ]
                ),
            ),
            ("request", dict(receiver=HVA, hypothesis="H1")),
        ],
        HVA: [query(layer="functional")],
    }
    captures = {"EXAMPLE": {VRRP: MASTER, "display version": "Example device version\n"}}
    store, _ = await run(tmp_path, captures, actions, root=SCOPING)
    root = tmp_path / "work"
    evidence = root / "evidence/evidence.json"
    index = evidence.with_name("evidence_index.json")
    assert "Example device version" not in index.read_text()
    full = json.loads(evidence.read_text())
    assert full["evidence"]["E1"].pop("text") == "Example device version\n"
    assert full == json.loads(index.read_text())
    entry = json.loads(evidence.read_text())["evidence"]["E1"]
    assert entry["path"] == "EXAMPLE/display_version.txt" and entry["registered_by"] == "A2"
    assert not (root / "A1/cognition").exists()
    for actor in ("A1", "A2", "A3"):
        assert (root / actor / "evidence/evidence_index.json").samefile(index)
        assert not index.stat().st_mode & 0o222
        assert (root / actor / "evidence/evidence.json").samefile(evidence)
        assert not evidence.stat().st_mode & 0o222
    for actor in ("A2", "A3"):
        for name in ("graph.json", "graph.md"):
            file = root / "cognition" / name
            assert (root / actor / "cognition" / name).samefile(file)
            assert not file.stat().st_mode & 0o222
    graph = json.loads((root / "cognition/graph.json").read_text())
    assert graph["hypotheses"][0]["ref"] == "H1@1"
    assert graph["relations"][0]["source"] == "E1"
    assert not graph["pending"]
    with store.transaction() as tx:
        assert "E1" not in material_delivered(tx, CASE, "A3")
    shared = tmp_path / "work/topology"
    assert {p.name for p in shared.iterdir()} == {
        "physical.json",
        "l2.json",
        "l3.json",
        "functional.json",
        "functional.md",
        "observation_index.json",
    }
    assert json.loads((shared / "physical.json").read_text())["nodes"][0]["id"] == "EXAMPLE"
    index = json.loads((shared / "observation_index.json").read_text())["observations"]
    assert {row["path"] for row in index.values()} == {
        "EXAMPLE/display_version.txt",
        "EXAMPLE/display_vrrp_verbose.txt",
    }
    for actor in ("A1", "A2", "A3"):
        folder = tmp_path / "work" / actor / "topology"
        private = folder.parent / "ledger/ledger.json"
        assert private.exists() == (actor == "A2")
        assert (folder / "ledger.json").exists() == (actor == "A2")
        if actor == "A2":
            assert (folder / "ledger.json").samefile(private)
        for file in shared.iterdir():
            assert (folder / file.name).samefile(file)
            assert not file.stat().st_mode & 0o222


async def test_logical_batch_and_delegation(tmp_path):
    relation = dict(
        action="add",
        layer="functional",
        source="EXAMPLE:Vlanif20",
        relation="virtual_ip",
        target="192.0.2.1",
        basis="observed",
        evidence_refs=["E1"],
    )
    tool = "update_logical_topology"
    evidence = ("read_evidence", dict(evidence_id="E1"))
    actions = {
        GDA: [
            (
                "record_evidence",
                dict(path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]]),
            ),
            evidence,
            (
                tool,
                dict(
                    updates=[
                        relation,
                        relation,
                        dict(relation, basis="unresolved", source="DENIED", evidence_refs=["E77"]),
                        dict(relation, action="revise", id="LT1", note="Check master"),
                        dict(relation, layer="l2", vlan=20),
                        dict(action="retract", id="LT3"),
                    ]
                ),
            ),
            (
                "update_hypothesis",
                dict(
                    hypotheses=[
                        dict(mechanism="An interface fault may break reachability.", sources=["E1"])
                    ]
                ),
            ),
            ("request", dict(receiver=HVA, hypothesis="H1")),
        ],
        HVA: [
            evidence,
            (
                tool,
                dict(
                    updates=[
                        dict(action="retract", id="LT2"),
                        dict(
                            action="challenge",
                            id="LT2",
                            note="Check peer | state",
                            evidence_refs=["E1"],
                        ),
                        dict(relation, basis="inferred", relation="depends_on"),
                    ]
                ),
            ),
            query(layer="functional"),
        ],
    }
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions)
    with store.transaction() as tx:
        events = tx.diagnosis_events(CASE)
        gda, hva = [e["feedback"] for e in events if e.get("name") == tool]
        assert gda["status"] == hva["status"] == "PARTIAL"
        assert gda["results"][1]["status"] == "UNCHANGED"
        assert {e["path"] for e in gda["errors"]} == {
            "updates[2].basis",
            "updates[2].source",
            "updates[2].evidence_refs[0]",
        }
        assert hva["errors"][0]["path"] == "updates[0].id"
        journal = [e for e in events if e["kind"] == "logical_topology_update"]
        assert len(journal) == 6 and journal[-1]["request"]
        (page,) = [e["feedback"]["derived"] for e in events if e.get("name") == "query_topology"]
    folder = tmp_path / "work/topology"
    data = json.loads((folder / "functional.json").read_text())
    assert data["rows"] == page["rows"]
    assert data["agent_relations"] == page["agent_relations"]
    assert [r["actor"] for r in data["agent_relations"]] == ["A1", "A2"]
    assert data["challenges"] == page["challenges"]
    assert data["challenges"][0]["challenges"] == "LT2"
    assert "Check peer &#124; state" in (folder / "functional.md").read_text()
    assert not json.loads((folder / "l2.json").read_text())["agent_relations"]


async def test_challenge_analyzer_and_filter_agent_relations(tmp_path):
    folder = tmp_path / "work/topology"

    def updates():
        row = json.loads((folder / "functional.json").read_text())["rows"][0]
        assert row["origin"] == "analyzer"
        item = dict(
            action="add",
            source="EXAMPLE",
            relation="uses",
            target="EXAMPLE:Vlanif20",
            basis="inferred",
            evidence_refs=["E1"],
        )
        return dict(
            updates=[
                dict(
                    action="challenge",
                    id=row["id"],
                    note="Recheck configuration",
                    evidence_refs=["E1"],
                ),
                dict(action="retract", id=row["id"]),
                dict(item, layer="l2", vlan=20),
                dict(item, layer="l3", dst_ip="192.0.2.1"),
                dict(item, layer="physical", origin="analyzer", evidence_refs=["E2", "O1"]),
            ]
        )

    actions = [
        ("record_evidence", dict(path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]])),
        ("read_evidence", dict(evidence_id="E1")),
        ("update_logical_topology", updates),
        query(layer="functional"),
        query(layer="l2", vlan=20, device="EXAMPLE"),
        query(layer="l2", vlan=30),
        query(layer="l3", dst_ip="192.0.2.1", relation="uses"),
        query(layer="l3", dst_ip="192.0.2.2"),
    ]
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions)
    with store.transaction() as tx:
        events = tx.diagnosis_events(CASE)
        (feedback,) = [e["feedback"] for e in events if e.get("name") == "update_logical_topology"]
        assert {e["path"] for e in feedback["errors"]} == {
            "updates[1].id",
            "updates[4].layer",
            "updates[4].origin",
            "updates[4].evidence_refs[0]",
            "updates[4].evidence_refs[1]",
        }
        page, *others = [
            e["feedback"]["derived"] for e in events if e.get("name") == "query_topology"
        ]
        assert page["rows"][0]["id"] == page["challenges"][0]["challenges"]
        assert [len(p["agent_relations"]) for p in others] == [1, 0, 1, 0]
        assert not tx.topology(CASE).nodes
    assert "Recheck configuration" in (folder / "functional.md").read_text()


async def test_verifier_graph_updates_without_topology(tmp_path):
    root = tmp_path / "work"

    def read_source():
        graph = json.loads((root / "A2/cognition/graph.json").read_text())
        assert graph["pending"] == [dict(hypothesis="H1@1", verifier="A2")]
        return dict(evidence_id="E1")

    def revise():
        graph = json.loads((root / "A1/cognition/graph.json").read_text())
        assert graph["reports"][0]["applicable"] and not graph["pending"]
        return dict(hypotheses=[dict(ref="H1@1", mechanism="A VRRP election fault.")])

    def report():
        actions[GDA] = [("update_hypothesis", revise)]
        graph = json.loads((root / "A1/cognition/graph.json").read_text())
        assert graph["claims"][0]["ref"] == "C1@1"
        return dict(
            request_id="Q1",
            references=["C1"],
            coverage="PARTIAL",
            verdict="SUPPORTED",
            reason="State only.",
        )

    actions = {
        GDA: [
            (
                "record_evidence",
                dict(path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]]),
            ),
            ("read_evidence", dict(evidence_id="E1")),
            (
                "update_hypothesis",
                dict(hypotheses=[dict(mechanism="A VRRP fault.", sources=["E1"])]),
            ),
            ("request", dict(receiver=HVA, hypothesis="H1")),
        ],
        HVA: [
            ("read_evidence", read_source),
            ("update_claim", dict(claims=[dict(statement="VRRP | Master", sources=["E1"])])),
            ("report", report),
        ],
    }
    await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, mode="disabled")
    graph = json.loads((root / "cognition/graph.json").read_text())
    assert not graph["pending"]
    assert graph["hypotheses"][0]["ref"] == "H1@2"
    assert graph["history"][0]["ref"] == "H1@1"
    assert all(edge["target"] != "H1@1" for edge in graph["relations"])
    assert graph["reports"] == [
        dict(
            hypothesis="H1@1",
            verifier="A2",
            coverage="PARTIAL",
            verdict="SUPPORTED",
            claims=["C1@1"],
            applicable=False,
        )
    ]
    assert "VRRP &#124; Master" in (root / "A1/cognition/graph.md").read_text()


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
async def test_shared_file_reads_do_not_deliver_sources():
    def bash(command):
        return "bash", dict(purpose="Inspect the shared files.", command=command)

    inspect = bash(
        "set -e; cat ../evidence/evidence_index.json ../cognition/graph.md; "
        "if echo bad >> ../evidence/evidence.json; then exit 10; fi; "
        "if echo bad >> ../cognition/graph.json; then exit 11; fi; echo checked"
    )
    actions = {
        GDA: [
            inspect,
            (
                "record_evidence",
                dict(path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]]),
            ),
            ("read_evidence", dict(evidence_id="E1")),
            (
                "update_hypothesis",
                dict(hypotheses=[dict(mechanism="A VRRP fault.", sources=["E1"])]),
            ),
            inspect,
            ("request", dict(receiver=HVA, hypothesis="H1")),
        ],
        HVA: [
            inspect,
            bash(
                "set -e; grep -F 'Vlanif20 is unreachable' /workspace/topology/question.txt; "
                "if echo bad >> /workspace/topology/question.txt; then exit 12; fi; echo checked"
            ),
            query(layer="functional"),
        ],
    }
    # Docker Desktop shares the home directory, but not necessarily pytest's temp root.
    with TemporaryDirectory(dir=Path.home()) as directory:
        store, _ = await run(Path(directory), {"EXAMPLE": {VRRP: MASTER}}, actions)
        with store.transaction() as tx:
            results = [
                e["feedback"]
                for e in tx.diagnosis_events(CASE)
                if e["kind"] == "action" and e["name"] == "bash"
            ]
            assert len(results) == 4
            assert all(r["exit_code"] == 0 and "checked" in r["output"] for r in results)
            assert "H1@1" not in results[0]["output"]
            assert all("H1@1" in r["output"] and "E1" in r["output"] for r in results[1:3])
            assert "Vlanif20 is unreachable from EXAMPLE." in results[3]["output"]
            assert "E1" not in material_delivered(tx, CASE, "A2")


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
async def test_shared_span_requires_personal_delivery():
    def bash(command):
        return "bash", dict(purpose="Check original VRRP lines.", command=command)

    actions = {
        GDA: [
            ("record_evidence", dict(path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]])),
            bash("grep E1 ../evidence/evidence.json"),
            ("update_hypothesis", dict(hypotheses=[dict(mechanism="A VRRP fault.", sources=["E1"])])),
            ("request", dict(receiver=HVA, hypothesis="H1")),
        ],
        HVA: [
            bash("jq -r '.evidence[\"E1\"].text' ../evidence/evidence.json"),
            ("update_claim", dict(claims=[dict(statement="VRRP Master", sources=["E1"])])),
            query(layer="functional"),
        ],
    }
    with TemporaryDirectory(dir=Path.home()) as directory:
        store, _ = await run(Path(directory), {"EXAMPLE": {VRRP: MASTER}}, actions)
        with store.transaction() as tx:
            for actor in ("A1", "A2"):
                assert received_content(tx, CASE, actor)("E1")
            assert any(e.get("name") == "update_claim" and e.get("outcome") == "EXECUTED"
                       for e in tx.diagnosis_events(CASE))


async def test_scoping_reuses_reciprocal_lldp_without_claiming_raw_delivery(tmp_path):
    command = "display lldp neighbor brief"
    captures = {
        "EXAMPLE": {command: "Local Neighbor Port TTL\r\nGE1 Other GE2 120\r\nGE3 THIRD GE4 99\n"},
        "OTHER": {command: "GE2 Example GE1 110\n"},
        "THIRD": {command: "No neighbors\n"},
        "DENIED": {command: "GE4 EXAMPLE GE3 100\n"},
    }
    actions = {
        SCOPING: [("handoff", dict(receiver=GDA, references=["Example", "OTHER", "e4"]))],
        GDA: [
            ("update_hypothesis", dict(hypotheses=[
                dict(mechanism="Check attachment", fault_targets=["Example"])])),
            ("request", dict(receiver=HVA, hypothesis="H1", targets=["Example"])),
        ],
        HVA: [query(layer="physical")],
    }
    store, reads = await run(tmp_path, captures, actions, root=SCOPING)
    assert not reads
    with store.transaction() as tx:
        pool = tx.topology(CASE)
        assert set(pool.nodes) == {"EXAMPLE", "OTHER", "EXAMPLE:GE1", "EXAMPLE:GE3", "OTHER:GE2"}
        assert pool.edges["e4"].relation == "peer_of"
        assert pool.edges["e4"].supports[0].sources == ["E1", "E3"]
        assert not material_delivered(tx, CASE, "A1")
        assert not received_content(tx, CASE, "A1")("E1")
        assert len(tx.instances(CASE)) == 3
        assert tx.message(CASE, "Q1")["targets"][0].startswith("topology:node:EXAMPLE@")
        assert len(tx.tasks(CASE)[tx.instances(CASE)["A2"]["task_id"]]) == 3
    evidence = json.loads((tmp_path / "work/evidence/evidence.json").read_text())["evidence"]
    assert evidence["E1"]["text"] == "GE1 Other GE2 120\r\n"
    assert evidence["E1"]["registered_by"] == "Host"


async def test_physical_import_rolls_back_if_evidence_budget_is_exhausted(tmp_path, monkeypatch):
    from anthill.host.exceptions import BudgetExceeded

    def exhausted(tx, case, quotas, *args, **kwargs):
        assert quotas[BudgetResource.MODEL_RAW_BYTES] > 0
        raise BudgetExceeded("MODEL_RAW_BYTES")

    monkeypatch.setattr("anthill.host.physical.reserve_tool", exhausted)
    command = "display lldp neighbor brief"
    captures = {"EXAMPLE": {command: "GE1 OTHER GE2 120"}, "OTHER": {command: "GE2 EXAMPLE GE1 99"}}
    store, _ = await run(tmp_path, captures, [query(layer="physical")], root=SCOPING)
    with store.transaction() as tx:
        assert not tx.topology(CASE).nodes
        assert not tx.spans(CASE, limit=-1)
        assert not any(e["kind"] == "physical_restored" for e in tx.diagnosis_events(CASE))


async def test_delivered_mixed_case_device_can_be_targeted_by_inventory_name(tmp_path):
    actions = {
        SCOPING: [
            record_nodes(["task:question"], dict(id="Example", type="device"),
                         basis="unresolved", note="Check attachment."),
            ("handoff", dict(receiver=GDA, references=["Example"])),
        ],
        GDA: [
            ("update_hypothesis", dict(hypotheses=[
                dict(mechanism="Check attachment", fault_targets=["Example"])])),
            ("request", dict(receiver=HVA, hypothesis="H1", targets=["EXAMPLE"])),
        ],
        HVA: [query(layer="physical")],
    }
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, root=SCOPING)
    with store.transaction() as tx:
        assert tx.message(CASE, "Q1")["targets"][0].startswith("topology:node:Example@")


@pytest.mark.parametrize("partial", [False, True])
async def test_claim_batch_delivery_and_report(tmp_path, partial):
    claims = [
        dict(statement="State is Master.", sources=["E1"]),
        dict(statement="Interface is Vlanif20.", sources=["E1"]),
        dict(statement="Virtual IP is 192.0.2.1.", sources=["E1"]),
    ]
    if partial:
        claims.extend([
            dict(statement="Virtual Router is 1.", sources=["E1"]),
            dict(statement="Vlanif20 has a VRRP instance.", sources=["E1"]),
        ])
        for i in (0, 2, 3):
            claims.insert(i, dict(statement=f"Unavailable {i}.", sources=["E999"]))
    refs = [f"C{i}@1" for i in range(1, 6 if partial else 4)]

    def report():
        actions[GDA] = []
        return dict(request_id="Q1", references=refs, coverage="PARTIAL",
                    verdict="SUPPORTED", reason="Verified VRRP state.")

    actions = {
        GDA: [
            ("record_evidence", dict(
                path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]],
            )),
            ("update_hypothesis", dict(hypotheses=[dict(mechanism="A VRRP fault.")])),
            ("request", dict(receiver=HVA, hypothesis="H1@1")),
        ],
        HVA: [
            ("read_evidence", dict(evidence_id="E1")),
            ("update_claim", dict(claims=claims)),
            ("update_claim", dict(claims=[dict(ref="C3@1", relations=[
                dict(relation="SUPPORTS", target="H1@1", reason="Identifies the virtual IP.")
            ])])),
            ("report", report),
        ],
    }
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, mode="disabled")
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        batch, link = [e["feedback"] for e in events if e.get("name") == "update_claim"]
        assert batch["status"] == ("PARTIAL_SUCCESS" if partial else "RECORDED")
        assert batch["claims"] == refs
        assert link["relations_added"] == 1
        receipts = [e["refs"] for e in events if e["kind"] == "material_delivered"
                    and e["actor"] == "A2" and any(r.startswith("claim:") for r in e["refs"])]
        assert len(set(receipts[0])) == len(refs)
        assert receipts[1] == [receipts[0][2]]
    graph = json.loads((tmp_path / "work/cognition/graph.json").read_text())
    assert graph["reports"][0]["claims"] == refs
    assert not graph["pending"]


async def test_hypothesis_delivery_requires_next_model_input(tmp_path):
    actions = [
        ("update_hypothesis", dict(hypotheses=[dict(mechanism="A VRRP fault.")])),
        ("update_hypothesis", dict(hypotheses=[dict(ref="H1@1", mechanism="Election fault.")])),
        ("update_hypothesis", dict(hypotheses=[dict(ref="H1@2", mechanism="Election fault.")])),
        ("update_hypothesis", dict(hypotheses=[dict(ref="H1@2", mechanism="Priority fault.")])),
    ]
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, mode="disabled")
    with store.transaction(write=False) as tx:
        updates = [e["feedback"] for e in tx.diagnosis_events(CASE)
                   if e.get("name") == "update_hypothesis"]
        assert [f["status"] for f in updates] == ["UPDATED", "UPDATED", "UNCHANGED", "UPDATED"]
        assert updates[-1]["hypotheses"][0]["ref"] == "H1@3"
        assert sorted(r.split("@")[1] for r in material_delivered(tx, CASE, "A1")
                      if r.startswith("hyp:")) == ["1", "2"]


async def test_claim_receipts_require_complete_batch_on_wire(tmp_path, monkeypatch):
    from anthill.contracts.errors import ContractViolation
    from anthill.host.harness import HarnessTools

    checked = []
    original = HarnessTools.record_decision

    def check_wire(tools, turn, wire, reply):
        if tools.previous and tools.previous[0][1] == "update_claim":
            body = json.loads(wire)
            block = body["messages"][-1]["content"][0]["content"][0]
            result = json.loads(block["text"])
            if result["claims"]:
                assert result["statements"] == {"C1@1": "Master.", "C2@1": "Vlanif20."}
                del result["statements"]["C2@1"]
                block["text"] = json.dumps(result, ensure_ascii=False)
                with pytest.raises(ContractViolation, match="TOOL_RESULT_NOT_DELIVERED"):
                    original(tools, turn, json.dumps(body).encode(), reply)
                with tools.store.transaction(write=False) as tx:
                    delivered = material_delivered(tx, CASE, "A2")
                    assert not any(r.startswith("claim:") for r in delivered)
            checked.append(result["claims"])
        return original(tools, turn, wire, reply)

    monkeypatch.setattr(HarnessTools, "record_decision", check_wire)
    actions = {
        GDA: [
            ("record_evidence", dict(
                path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]],
            )),
            ("update_hypothesis", dict(hypotheses=[dict(mechanism="A VRRP fault.")])),
            ("request", dict(receiver=HVA, hypothesis="H1@1")),
        ],
        HVA: [
            ("read_evidence", dict(evidence_id="E1")),
            ("update_claim", dict(claims=[dict(statement=s, sources=["E1"])
                                          for s in ("Master.", "Vlanif20.")])),
            ("update_claim", dict(relations=[dict(source="E1", target="H1@1",
                                                  relation="REFUTES", reason="Active.")])),
            ("read_evidence", dict(evidence_id="E1")),
        ],
    }
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, mode="disabled")
    assert checked == [["C1@1", "C2@1"], []]
    with store.transaction(write=False) as tx:
        assert len([r for r in material_delivered(tx, CASE, "A2") if r.startswith("claim:")]) == 2


async def test_q81_vpn_capture_query_and_evidence_recovery(tmp_path, monkeypatch):
    from anthill.host.harness import HarnessTools

    responses = []
    invoke = HarnessTools.invoke

    async def capture(tools, calls, ordinal, wire):
        result = await invoke(tools, calls, ordinal, wire)
        if calls[0][0] == "record_evidence":
            responses.append(result)
        return result

    monkeypatch.setattr(HarnessTools, "invoke", capture)
    command = "display ip routing-table vpn-instance vpn4"
    data = json.loads((Path(__file__).parents[1] / "fixtures/q81/vpn.json").read_text())
    text = next(row["text"] for row in data["outputs"] if row["command"] == command)
    store, reads = await run(tmp_path, {"EXAMPLE": {command: text}, "DENIED": {command: text}}, [
        query(layer="l3", vrf="vpn4", dst_ip="40.1.1.20"),
        ("record_evidence", dict(observation_id="O1", line_ranges=[[9, 9], [10, 10]])),
        ("read_evidence", dict(evidence_id="E1")),
        ("record_evidence", dict(observation_id="O1", line_ranges=[[9, 9], [10, 10]])),
    ])
    assert [r["missing_originals"] for r in responses] == [["E1", "E2"], ["E2"]]
    assert all("read_evidence" in r["next_step"] for r in responses)
    assert not reads
    with store.transaction() as tx:
        events = list(tx.diagnosis_events(CASE))
        page = next(e["feedback"]["derived"] for e in events if e.get("name") == "query_topology")
        assert page["vrf"] == "vpn4"
        assert [r["source"] for r in page["rows"]] == ["EXAMPLE"]
    layer = json.loads((tmp_path / "work/topology/l3.json").read_text())
    assert {r["device"] for r in layer["vrfs"]["vpn4"]["routes"]} == {"EXAMPLE"}


async def test_q81_verification_notices_and_ledger_are_advisory(tmp_path, monkeypatch):
    from anthill.host.harness import HarnessTools

    data = json.loads((Path(__file__).parents[1] / "fixtures/q81/verification.json").read_text())
    device = "SITE2-SERVERLEAF-02-B"
    responses = []
    invoke = HarnessTools.invoke

    async def capture(tools, calls, ordinal, wire):
        result = await invoke(tools, calls, ordinal, wire)
        responses.append((tools.role, result, tools.reminder))
        return result

    monkeypatch.setattr(HarnessTools, "invoke", capture)
    actions = {
        GDA: [
            ("update_ledger", dict(updates=[dict(device=device, status="PENDING")])),
            ("update_hypothesis", dict(hypotheses=[dict(
                mechanism=data["hypothesis"]["mechanism"], fault_targets=[device],
            )])),
            ("request", dict(receiver=HVA, hypothesis="H1@1", instruction=data["request"])),
        ],
        HVA: [
            ("record_evidence", dict(
                path=f"{device}/display_ospf_peer.txt", line_ranges=[span],
            ))
            for span in [[5, 7], [6, 7], [8, 9], [10, 11], [15, 17], [18, 19], [20, 21], [22, 22]]
        ],
    }
    store, reads = await run(tmp_path, {device: {"display ospf peer": data["ospf_peer"]}}, actions)
    assert not reads
    with store.transaction(write=False) as tx:
        questions = [
            r for r in tx.ledger_entries(CASE, "T0")
            if r.get("feature") == "OSPF" and r.get("question")
        ]
    assert len(questions) == 2 and all(r["status"] == "PENDING" for r in questions)
    assert set(responses[1][1]["ledger_candidates"]["H1@1"]) == {r["item_id"] for r in questions}
    assert responses[4][1]["span_review"]["E2"]["overlaps"] == {"E1": [6, 7]}
    assert responses[4][1]["missing_originals"] == ["E2"]
    assert all(not notice for _, _, notice in responses[:-1])
    assert responses[-1][0] == HVA and "8 new spans" in responses[-1][2]
