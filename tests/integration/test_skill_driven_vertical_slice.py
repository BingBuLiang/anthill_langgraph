"""Model-side Skill guidance remains distinct from actually observed configuration and state."""

import json
from pathlib import Path

from test_runtime_evaluation import CASE, diagnose, feedback_from_wire

from anthill.case.records import CaseStatus
from anthill.host.policy import HostPolicy
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge.skills import SkillRegistry
from types import SimpleNamespace
from test_runtime_evaluation import OfflineEnvironment
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.cli_policy import FRR_READ_POLICY
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from datetime import UTC, datetime
from anthill.network.reads import READ_CLI
from anthill.tools.feedback import action_feedback

OSPF_EXSTART_OUTPUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "ExStart/-", "ifaceName": "eth0"}]}}
)


class OfflineOspf(OfflineEnvironment):
    directory = SimpleNamespace(lab_name="offline",devices=frozenset({"CE","ISP"}),)

    def with_raw_outputs(self,outputs):
        self.outputs = outputs
        return self

    def gateway(self,**kwargs):
        return GatekeepingReadGateway(self,cli_policy=FRR_READ_POLICY,device_platforms={"CE":"frr"},**kwargs)

    async def read(self,request):
        data = OSPF_EXSTART_OUTPUT.encode()
        raw = RawOutputRef(stream="stdout",digest=self.outputs.put(data),captured_bytes=len(data),capture_complete=True)
        return ObservationRecord(case_id=request.case_id,request_id=request.request_id,observation_id="fixture",
            device=request.device,operation="READ_CLI",request=request,status="SUCCEEDED",query_dispatched=True,
            collected_at=datetime.now(UTC),raw_archive_status="AVAILABLE",raw_output_refs=(raw,),
            payload={"config_epoch":"cfg","state_epoch":"state","executed_command":request.command,"cli_status":"OUTPUT_PRESENT"})


async def test_skill_driven_ospf_vertical_slice_and_epistemic_isolation(tmp_path, monkeypatch):
    turn = 0
    submitted = []
    saved = {}
    store = SQLiteDomainStore(tmp_path / "case.db")
    environment = OfflineOspf()

    def respond(ctx):
        nonlocal turn
        turn += 1
        feedback = feedback_from_wire(ctx, submitted[-1])
        if turn == 1:
            return [("load_skill", {"skill_id": "diagnostic.ospf"})]
        if turn == 2:
            [load] = feedback
            assert load["status"] == "LOADED" and load["content"]
            assert load["skill_id"] == "diagnostic.ospf"
            assert "result" not in load and "outcome" not in load
            saved["skill"] = load["skill_id"]
            return [
                (
                    "read_cli",
                    {
                        "device": "CE",
                        "command": "show ip ospf neighbor json",
                        "purpose": "Observe the neighbor state suggested by the guide.",
                    },
                )
            ]
        if turn == 3:
            assert not {"physical_reads", "reused"} & feedback[0]["result"].keys()
            assert saved["skill"] not in ctx["projection"]["material_refs"]
            return [
                (
                    "record_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "An adjacency failure may explain the symptoms.",
                                "fault_targets": ["CE"],
                                "rationale": "Test the skill-vs-fact boundary.",
                                "sources": [saved["skill"]],
                            }
                        ]
                    },
                )
            ]
        if turn == 4:
            assert feedback[0]["outcome"] == "REJECTED"
            return [
                (
                    "save_diagnosis",
                    {
                        "kind": "ABSTAIN",
                        "reason": "Guidance alone does not establish a cause.",
                    },
                )
            ]
        return [
            ("finish_diagnosis", {"note": "No established cause.", "results": [feedback[0]["result"]]})
        ]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        environment=environment,
        question="An OSPF peer is unreachable from CE.",
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}), allowed_operations=frozenset({READ_CLI})
        ),
    )
    assert result.status is CaseStatus.ABSTAINED
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        logs = tx.diagnosis_events(CASE)
        assert not any(e["kind"] == "cognition_committed" for e in logs)
        loads = [
            e
            for e in logs
            if e.get("name") == "load_skill"
            and (action_feedback(e) or {}).get("status") == "LOADED"
        ]
        assert [action_feedback(e)["skill_id"] for e in loads] == ["diagnostic.ospf"]
        [observation] = tx.observations(CASE)
        assert observation.operation == READ_CLI
        assert not tx.spans(CASE)
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1


def test_declarative_skill_extension_cost_without_core_code_changes(tmp_path: Path) -> None:
    # Add a brand-new declarative Skill without touching Python core, Schemas, Parsers, or Checkers
    skill_dir = tmp_path / "vendors" / "frr_extra"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "skill_id: vendor.frr.isis_preview\n"
        "version: 1.0.0\n"
        "kind: vendor\n"
        "summary: Experimental IS-IS CLI guide.\n"
        "applicability:\n"
        "  vendor: frrouting\n"
        "  os_family: frr\n"
        "  os_versions: []\n"
        "topics:\n"
        "  - isis\n"
        "related_capabilities: []\n"
        "references: []\n"
        "---\n\n"
        "Try `show isis neighbor`.\n",
        encoding="utf-8",
    )
    from anthill.knowledge.skills import SkillService
    from anthill.knowledge.tools import LoadSkillTool
    from anthill.tools import ToolContext

    reg = SkillRegistry.from_directory(tmp_path)
    service = SkillService(reg, platforms={"frr"})
    loaded = service.get("vendor.frr.isis_preview")
    assert loaded is not None and loaded.skill_id == "vendor.frr.isis_preview"
    feedback = LoadSkillTool().execute(
        {"skill_id": "vendor.frr.isis_preview"},
        ToolContext(case_id="case", agent_id="agent", role="diagnosis.general", skills=service),
    ).wire()
    assert feedback["status"] == "LOADED"
    # Even though the new Skill mentions `show isis neighbor`, CommandSafetyPolicy still denies it
    from anthill.network.cli_policy import FRR_READ_POLICY

    assert (
        FRR_READ_POLICY.admit(platform="frr", command="show isis neighbor").admitted
        is False
    )
