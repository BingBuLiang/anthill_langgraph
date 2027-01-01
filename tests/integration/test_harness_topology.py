"""Offline DSH domain callbacks with real case, archive and ledger transactions."""

import json

import pytest
from test_ca_a_structural_discovery import RecordedInventory, query, read
from test_runtime_evaluation import CASE, GDA

from anthill.agents.workspace import WorkspaceConfig
from anthill.ctbench.session import CTBenchEnvironment, CTBenchSession
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.entrypoints.input import StartDiagnosisCommand
from anthill.host.budget import BudgetResource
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

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    async def run_session(self, tools, prompt, charge):
        assert tools.hooks["project"] is None
        assert "recall_context" not in tools.menu
        content = [dict(type="text", text=prompt)]
        for i, (name, args) in enumerate(self.actions):
            uid = f"call{i}"
            wire = json.dumps(dict(messages=[dict(role="user", content=content)]))
            result = await tools.invoke([(name, args, uid)], 0, wire.encode())
            assert result["status"] not in {"FAILED", "REJECTED"}, result
            content = [
                dict(
                    type="tool_result",
                    tool_use_id=uid,
                    content=[dict(type="text", text=json.dumps(result, ensure_ascii=False))],
                )
            ]
        raise TimeoutError  # Stop at the end of the scripted responses.


async def run(tmp_path, captures, actions, *, live=False, mode="adaptive"):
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
    app = VerificationCaseApplication(
        environment=env,
        domain_store=store,
        root=GDA,
        workspace=config,
        topology_mode=mode,
        allow_model_raw_output=True,
        host_policy=HostPolicy(
            readable_devices=frozenset(captures) - {"DENIED"},
            allowed_operations=frozenset({READ_CLI}),
        ),
        model_factory=lambda *_: Offline(tmp_path / "work", actions),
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
        if mode == "disabled":
            assert not view.outputs
            return
        assert {o.device for o in view.outputs} == {"EXAMPLE", "OTHER", "OUTSIDE"}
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
        assert json.loads((tmp_path / "work/A1/topology/ledger.json").read_text()) == rows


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
    store, reads = await run(
        tmp_path, captures, [read(VRRP), lookup, read(VRRP), lookup], live=True
    )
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
        assert len(tx.observations(CASE)) == 2
        assert TopologyView().select(tx, CASE).outputs[0].observation_id == "O2"
        raw = tx.observation(CASE, "O2").outputs[0]
        blob = tx.raw_outputs(CASE).case_directory() / "sha256" / raw.digest[:2] / raw.digest
        blob.write_bytes(b"x" * raw.captured_bytes)
        invalid = TopologyView().select(tx, CASE)
        assert not invalid.outputs and invalid.gaps == 1
        tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="new")
        assert not TopologyView().select(tx, CASE).outputs
