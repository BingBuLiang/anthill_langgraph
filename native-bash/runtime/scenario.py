"""Fixed offline scenario using real Case state, authorization and tool dispatch."""

from time import time
from types import SimpleNamespace

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.workspace import WorkspaceConfig
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.observations import ContextEpochs
from anthill.host.budget import ACCESS_LIMITS, BudgetResource
from anthill.host.dispatch import start
from anthill.host.executor import runtime_hooks
from anthill.host.harness import HarnessTools
from anthill.host.history import (
    SCOPING,
)
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CASE = "case:sdk"
QUESTION = "LEFT cannot reach RIGHT."
TOOLS = {
    "bash",
    "record_topology",
    "record_evidence",
    "read_evidence",
    "update_claim",
    "update_hypothesis",
    "request",
    "report",
    "handoff",
    "save_diagnosis",
}


class Scenario(HarnessTools):
    def __init__(self, root, workspace):
        self.store = SQLiteDomainStore(root / "case.db")
        options = WorkspaceConfig.load(
            {"ANTHILL_WORKSPACE_ENABLED": "true", "ANTHILL_BASH_ENABLED": "true"}
        )
        self.roles = AgentRoleRegistry.from_package(workspace=options)
        self.hooks = runtime_hooks(
            roles=self.roles,
            store=self.store,
            read_gateway=None,
            allow_model_raw_output=True,
            workspace=workspace,
            options=options.model_dump(),
        )
        task = TaskContract(
            question=QUESTION,
            goal=DiagnosisGoal.single_symptom(QUESTION),
            readable_devices={"LEFT", "RIGHT"},
            allowed_operations={"READ_CLI"},
        )
        catalog = {}
        for device in task.readable_devices:
            folder = root / "2" / device
            folder.mkdir(parents=True)
            (folder / "ip_addr.txt").write_bytes(b"link DOWN\n")
            catalog[device] = ["ip addr"]
        workspace.populate(
            SimpleNamespace(
                capture_root=root / "2",
                question_number=2,
                command_catalog=catalog,
                raw_outputs=self.store.raw_outputs(CASE),
            ),
            task,
        )
        with self.store.transaction() as tx:
            tx.create(CaseRecord(case_id=CASE, task=task))
            tx.record(
                CASE,
                kind="runtime_epochs",
                **ContextEpochs(config_epoch="cfg", state_epoch="state").model_dump(),
            )
            start(
                tx,
                CASE,
                SCOPING,
                self.roles,
                self.hooks["authorize"],
                dict(deadline=time() + 120, token_bound=1200000),
                {**ACCESS_LIMITS, BudgetResource.LLM_CALL: 32},
            )

        super().__init__(self.store, CASE, self.roles, self.hooks, None, TOOLS)
