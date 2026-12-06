"""Exercise verifier skill discovery through the real case orchestration."""

import json

from native_tool_fixture import ScriptedVerificationFixture

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus
from anthill.network.environment import LabEnvironment


async def test_verifier_discovers_loads_and_recovers_skill_feedback(
    tmp_path, monkeypatch, fake_docker
):
    lab, endpoint, engine = "skill-test", "ssh://server4", "engine-abc"
    nodes = ("client", "ce", "isp", "origin", "server")
    fake_docker.configure(
        {
            "endpoint": endpoint,
            "info": {"stdout": json.dumps(engine)},
            "ps": {"stdout": "\n".join(json.dumps([f"clab-{lab}-{n}", lab, n]) for n in nodes)},
            "inspect": {
                "stdout": json.dumps(
                    [
                        "b" * 64,
                        f"/clab-{lab}-ce",
                        "frrouting/frr:8.4",
                        "running",
                        lab,
                        "ce",
                    ]
                )
            },
            "exec": {"stdout": '{"routes": {}}'},
        }
    )
    for name in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(name, raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"ANTHILL_NETWORK_MODE=containerlab\nANTHILL_CONTAINERLAB_NAME={lab}\n"
        f"ANTHILL_DOCKER_ENDPOINT={endpoint}\nANTHILL_DOCKER_ENGINE_ID={engine}\n"
        f"ANTHILL_DOCKER_CLI={fake_docker.binary}\n"
    )
    environment = LabEnvironment.from_env(dotenv_path=dotenv)
    calls = []
    general = []

    class Model(ScriptedVerificationFixture):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({"seed_hints": ["CE"]})
            if role == "diagnosis.general":
                general.append(payload)
                if len(general) == 1:
                    assert not payload["context_pack"].get("knowledge_slices")
                    return schema.model_validate(
                        {
                            "hypotheses": [
                                {"ref": "H1", "mechanism": "Missing route", "rationale": "Symptom"}
                            ],
                            "critical_unknowns": [
                                {
                                    "ref": "U1",
                                    "question": "Is the route present?",
                                    "hypothesis_refs": ["H1"],
                                }
                            ],
                            "action": {
                                "kind": "VERIFY_FORMAL",
                                "requested_operation": "READ_BGP_ROUTE",
                                "goal": {
                                    "mode": "premise",
                                    "question": "Is the route present?",
                                    "related_hypotheses": ["H1"],
                                    "purpose": "RESOLVE_CAUSAL_LINK",
                                },
                                "question_ref": "U1",
                                "targets": [
                                    {
                                        "device": "CE",
                                        "vrf": "default",
                                        "afi_safi": "ipv4",
                                        "table": "loc_rib",
                                        "prefix": "10.10.10.0/24",
                                    }
                                ],
                            },
                        }
                    )
                return schema.model_validate(
                    {
                        "hypotheses": [],
                        "critical_unknowns": [],
                        "action": {"kind": "ABSTAIN", "reason": "Need more evidence"},
                    }
                )
            assert role == "diagnosis.verifier"
            calls.append(payload)
            step = len(calls)
            if step == 1:
                assert not payload["context"].get("knowledge_slices")
                action = {
                    "kind": "LOAD_SKILL",
                    "request": {"query": "ospf", "purpose": "Discover relevant guidance"},
                }
            elif step == 2:
                feedback = payload["context"]["skill_feedback"]
                assert feedback["status"] == "CATALOG_SEARCHED"
                assert any(
                    row["skill_id"] == "diagnostic.ospf" for row in feedback["matching_skills"]
                )
                action = {
                    "kind": "LOAD_SKILL",
                    "request": {
                        "skill_id": "diagnostic.not_found",
                        "purpose": "Try a missing skill",
                    },
                }
            elif step == 3:
                assert payload["context"]["skill_feedback"]["status"] == "NOT_FOUND"
                action = {
                    "kind": "LOAD_SKILL",
                    "request": {"skill_id": "diagnostic.ospf", "purpose": "Read OSPF guidance"},
                }
            elif step == 4:
                assert payload["context"]["skill_feedback"]["status"] == "LOADED"
                row = next(
                    s
                    for s in payload["context"]["knowledge_slices"]
                    if s["skill_id"] == "diagnostic.ospf"
                )
                assert "OSPF neighbors progress" in row["content"]
                return schema.model_validate({"action": {"kind": "INVALID"}})
            elif step == 5:
                assert payload["tool_feedback"]["code"] == "TOOL_NOT_EXPOSED"
                assert payload["context"]["skill_feedback"]["status"] == "LOADED"
                assert any(
                    "OSPF neighbors progress" in row["content"]
                    for row in payload["context"]["knowledge_slices"]
                )
                action = {
                    "kind": "LOAD_SKILL",
                    "request": {"skill_id": "diagnostic.ospf", "purpose": "Reuse guidance"},
                }
            else:
                assert payload["context"]["skill_feedback"]["status"] == "REUSED"
                assert any(
                    "OSPF neighbors progress" in row["content"]
                    for row in payload["context"]["knowledge_slices"]
                )
                action = {"kind": "STOP", "reason": "More evidence needed"}
            return schema.model_validate({"action": action})

    model = Model()
    store = SQLiteDomainStore(tmp_path / "case.db")
    app = VerificationCaseApplication(
        environment=environment, domain_store=store, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: model
    )
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:verifier-skill",
            scenario_id="scenario:skill",
            question="Destination 10.10.10.0/24 is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )
    assert result.status is CaseStatus.ABSTAINED
    assert len(calls) == 6
    # Catalog lookup, a missing skill, and a successful load do not spend a
    # verifier network read; model calls and the deadline remain enforced.
    progress = [call["progress"] for call in calls]
    assert len({p["remaining_budget"]["NETWORK_READ"] for p in progress[:4]}) == 1
    assert progress[0]["remaining_budget"]["LLM_CALL"] > progress[3]["remaining_budget"]["LLM_CALL"]
    assert all(p["remaining_seconds"] > 0 for p in progress)
    assert all(a["remaining_seconds"] >= b["remaining_seconds"] for a, b in zip(progress, progress[1:]))
    assert all(call["goal"] == calls[0]["goal"] for call in calls)
    events = [
        row
        for row in result.diagnosis_trace
        if row["kind"] in {"skill_loaded", "skill_discovered", "verification_model_failure"}
    ]
    discoveries = [row["payload"] for row in events if row["kind"] == "skill_discovered"]
    loads = [row["payload"] for row in events if row["kind"] == "skill_loaded"]
    assert len(discoveries) == 1 and discoveries[0]["matches"] > 0
    assert [row["status"] for row in loads][-2:] == ["LOADED", "REUSED"]
    assert all(row["actor"] == discoveries[0]["actor"] for row in loads)
    assert loads[-2]["skill_id"] == "diagnostic.ospf"
    assert not general[-1]["context_pack"].get("knowledge_slices")
    assert any(
        row["kind"] == "verification_model_failure"
        and row["payload"]["decision"] == "CORRECT_SCHEMA"
        for row in events
    )


async def test_scoping_reused_skill_is_not_rejected_and_restoration_is_progress(
    tmp_path, monkeypatch, fake_docker
):
    from anthill.knowledge.skills import SkillSessionState

    original_init = SkillSessionState.__init__

    def constrained_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.max_total_chars = 1600
        self.max_slice_chars = 1000
        self.max_skill_chars = 1600

    monkeypatch.setattr(SkillSessionState, "__init__", constrained_init)
    lab, endpoint, engine = "skill-test", "ssh://server4", "engine-abc"
    fake_docker.configure({
        "endpoint": endpoint,
        "info": {"stdout": json.dumps(engine)},
        "ps": {"stdout": json.dumps([f"clab-{lab}-ce", lab, "ce"])},
        "inspect": {"stdout": json.dumps([
            "b" * 64, f"/clab-{lab}-ce", "frrouting/frr:8.4", "running", lab, "ce",
        ])},
        "exec": {"stdout": '{"routes": {}}'},
    })
    for name in (
        "ANTHILL_NETWORK_MODE", "ANTHILL_CONTAINERLAB_NAME", "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID", "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(name, raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"ANTHILL_NETWORK_MODE=containerlab\nANTHILL_CONTAINERLAB_NAME={lab}\n"
        f"ANTHILL_DOCKER_ENDPOINT={endpoint}\nANTHILL_DOCKER_ENGINE_ID={engine}\n"
        f"ANTHILL_DOCKER_CLI={fake_docker.binary}\n"
    )
    scoping = []

    class Model:
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping" and "draft" in payload:
                return schema.model_validate({"seed_hints": ["CE"]})
            if role == "diagnosis.general":
                return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "Done"}})
            raise AssertionError(f"Unexpected structured role: {role}")

        async def propose_tools(self, role, instructions, messages, tools):
            assert role == "diagnosis.scoping"
            payload = json.loads(messages[-1]["content"])
            scoping.append(payload)
            step = len(scoping)
            if step == 1:
                action = {"load_skill": {"skill_id": "diagnostic.ospf"}}
            elif step == 2:
                action = {"load_skill": {"skill_id": "diagnostic.ospf"}}
            elif step == 3:
                assert payload["context_pack"]["skill_feedback"]["status"] == "REUSED"
                assert "admission_feedback" not in payload
                action = {"load_skill": {"skill_id": "diagnostic.l3_reachability"}}
            elif step == 4:
                action = {"load_skill": {"skill_id": "diagnostic.ospf"}}
            else:
                assert payload["context_pack"]["skill_feedback"]["status"] == "REUSED"
                action = {"return_result": {"summary": "Done", "unresolved": ["Evidence"]}}
            kind, fields = next(iter(action.items()))
            assert kind in {tool["function"]["name"] for tool in tools}
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call-{step}", "type": "function",
                "function": {"name": kind, "arguments": json.dumps(fields)},
            }]}

    model = Model()
    app = VerificationCaseApplication(
        environment=LabEnvironment.from_env(dotenv_path=dotenv),
        domain_store=SQLiteDomainStore(tmp_path / "case.db"),
        model_factory=lambda _: model,
        scoping_limits=ScopingLimits(case_reserve=()),
    )
    result = await app.start(StartDiagnosisCommand(
        case_id="case:scoping-skill", scenario_id="scenario:skill",
        question="Destination 10.10.10.0/24 is unreachable from CE.",
        requested_read_devices={"CE"},
    ))
    turns = [row["payload"] for row in result.diagnosis_trace if row["kind"] == "scoping_turn"]
    assert len(scoping) == 5
    settled = [row for row in turns if "no_progress" in row]
    assert [row["progress"] for row in settled] == [False, True, False, True]
    assert "diagnostic.ospf" not in {
        row["skill_id"] for row in scoping[-1]["context_pack"].get("knowledge_slices", [])
    }
