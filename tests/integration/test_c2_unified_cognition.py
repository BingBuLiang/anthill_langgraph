"""Exercise the shared cognition tools through the production SDK and journal."""

import json
from datetime import UTC, datetime

import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
from anthill.network.environment import LabEnvironment


async def test_unified_cognition_from_actual_material_and_assignment(tmp_path, monkeypatch):
    command = "display ip interface brief"
    stdout = "Interface IP Address/Mask Physical Protocol VPN\n" + "".join(
        f"Vlanif{i} 192.0.2.{i}/24 up up --\n" for i in range(1, 31)
    )
    captures = []

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {
                    "status": "success",
                    "question_id": 1,
                    "devices": ["CE", "ISP"],
                    "device_count": 2,
                }
            else:
                assert payload["command"] == command
                captures.append(command)
                body = {
                    "status": "success",
                    "device_name": "CE",
                    "command_executed": command,
                    "result": stdout,
                }
            return HTTPReply(200, json.dumps(body).encode())

    monkeypatch.setattr(
        runtime_fixture,
        "LabEnvironment",
        lambda **_: CTBenchEnvironment(
            Replay(),
            1,
            {"CE": (command,), "ISP": (command,)},
        ),
    )
    refs = {}
    errors = []
    turns = []
    verifier = []
    snapshots = {}

    def scoping_reply(payload):
        if payload["context_pack"].get("observation_summary"):
            return tools_reply(
                "return_result", {"unresolved": ["Determine why traffic is affected."]}
            )
        return tools_reply(
            "read_cli", {"device": "CE", "command": command, "purpose": "Observe interfaces."}
        )

    options = {
        "devices": ("CE", "ISP"),
        "operations": {READ_CLI},
        "scoping_limits": ScopingLimits(max_calls=3, case_reserve=()),
        "quotas": {
            BudgetResource.MODEL_RAW_BYTES: len(stdout.encode()),
            BudgetResource.LLM_CALL: 32,
        },
    }

    def foreign_provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        return scoping_reply(json.loads(wire["messages"][-1]["content"]))

    foreign_dir = tmp_path / "foreign"
    foreign_dir.mkdir()
    with monkeypatch.context() as foreign_patch:
        _, foreign_store = await run_case(
            foreign_dir,
            foreign_patch,
            foreign_provider,
            scoping_only=True,
            case_id="case:foreign",
            **options,
        )
    with foreign_store.transaction(write=False) as tx:
        foreign = next(
            row.evidence_id
            for row in tx.evidence("case:foreign")
            if row.fact.get("kind") == "vrp_cli_topology"
        )

    def edge(source, target, relation="SUPPORTS"):
        return {
            "source_ref": source,
            "target_ref": target,
            "relation": relation,
            "reason": "This material bears on the stated target.",
        }

    def commit(*, claims=(), relations=()):
        if claims:
            assert not relations
            return tools_reply("submit_claims", {"claims": list(claims)})
        return tools_reply("relate", {"relations": list(relations)})

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        menu = {row["function"]["name"]: row["function"] for row in wire["tools"]}
        if messages[0]["content"].startswith("# Scoping Agent"):
            assert not {"hypothesize", "revise", "claim", "relate"} & menu.keys()
            return scoping_reply(payload)
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier.append(wire)
            assert {"claim", "relate"} <= menu.keys()
            assert not {"hypothesize", "revise"} & menu.keys()
            graph = payload["context"]["cognition_graph"]
            assert refs["c1"] in {node["ref"] for node in graph["nodes"]}
            if len(verifier) == 1:
                assert not any(
                    row["evidence_id"] == refs["e25"] and row.get("fact")
                    for row in payload["context"]["evidence_summary"]
                )
                return commit(relations=[edge(refs["e25"], refs["c1"])])
            if len(verifier) == 2:
                assert "EVIDENCE_NOT_DELIVERED" in json.dumps(wire)
                return commit(relations=[edge(refs["c1"], refs["other"])])
            if len(verifier) == 3:
                assert "HYPOTHESIS_OUTSIDE_SCOPE" in json.dumps(wire)
                return commit(
                    claims=[
                        {
                            "ref": refs["c1"],
                            "status": "UNDETERMINED",
                            "rationale": "The assignment has yet to establish the cause.",
                        }
                    ],
                )
            if len(verifier) == 4:
                return commit(relations=[edge(refs["c1"], refs["h1"], "REFUTES")])
            assert len(verifier) == 5
            return tools_reply(
                "report",
                {
                    "status": "UNDETERMINED",
                    "rationale": "The complete mechanism remains open.",
                },
            )
        turns.append(wire)
        turn = len(turns)
        # Additional rounds exercise the separate claim and relation primitives.
        extra = {5: "initial_relations", 9: "cycle_a_b", 10: "cycle_evaluation", 16: "topology_ground"}
        phase = extra.get(turn)
        turn -= sum(index < turn for index in extra)
        pack = payload["context_pack"]
        graph = pack.get("cognition_graph") or {"nodes": [], "relations": []}
        nodes = {node["ref"]: node for node in graph["nodes"]}
        projected = {row["evidence_id"] for row in pack["evidence_summary"]}
        assert not projected
        assert len(pack["evidence_catalog"]) == 24
        assert all("fact" not in row for row in pack["evidence_catalog"])
        if turn == 1:
            assert "status" not in json.dumps(menu["hypothesize"]["parameters"])
            sources = {
                ref: node["id"]
                for node in pack["topology"]["nodes"]
                for origin in node.get("attribute_sources", {}).get(
                    node.get("same_attribute_sources_as", {}).get("reported_ip_prefix", "reported_ip_prefix"), []
                )
                for ref in origin["refs"]
            }
            refs["e25"] = sorted(set(sources) - projected)[0]
            refs["topology"] = sources[refs["e25"]]
            refs["other_topology"] = next(
                node for ref, node in sources.items() if ref != refs["e25"]
            )
            return tools_reply(
                "propose_hypotheses",
                {
                    "hypotheses": [
                        {
                            "mechanism": "Interface state contributes to the symptom.",
                            "rationale": "Evaluate the local interface.",
                            "fault_targets": ["CE"],
                        },
                        {
                            "mechanism": "An unrelated uplink may be unavailable.",
                            "rationale": "Keep a distinct explanation for the symptom.",
                        },
                    ]
                },
            )
        assert refs["e25"] not in projected
        if turn == 2:
            hypotheses = [node for node in nodes.values() if node["kind"] == "hypothesis"]
            assert len(hypotheses) == 2
            assert all(
                node["status"] == "UNASSESSED" and node["version"] == 1 for node in hypotheses
            )
            assert not graph["relations"] and "verify" in menu
            refs["h1"], refs["other"] = (
                next(node["ref"] for node in pack["epistemic_state"]["hypotheses"]
                     if node["mechanism"].startswith(start))
                for start in ("Interface state", "An unrelated uplink")
            )
            return commit(
                claims=[{"statement": "An incomplete inference.", "basis_refs": [refs["e25"]]}],
            )
        if turn == 3:
            assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
            assert len(nodes) == 2
            return tools_reply(
                "inspect_evidence", {"request": {"operation": "inspect", "ref": refs["e25"]}}
            )
        if turn == 4 and phase is None:
            material = pack["evidence_access_feedback"]["normalized_evidence"]
            assert material["fact"]["attributes"] and material["evidence_id"] == refs["e25"]
            return commit(
                claims=[
                    {
                        "ref": "local:c1",
                        "statement": "The interface reports a local IP prefix.",
                        "status": "PROVISIONAL",
                        "rationale": "The table reports the prefix.",
                        "basis_refs": [refs["e25"]],
                    },
                    {
                        "ref": "local:c2",
                        "statement": "The interface could participate in local forwarding.",
                    },
                ],
            )
        if phase == "initial_relations":
            refs["c1"] = next(node["ref"] for node in nodes.values()
                              if node.get("statement") == "The interface reports a local IP prefix.")
            refs["c2"] = next(node["ref"] for node in nodes.values()
                              if node.get("statement") == "The interface could participate in local forwarding.")
            return commit(relations=[
                edge(refs["e25"], refs["c1"]), edge(refs["e25"], refs["h1"]),
                edge(refs["c1"], refs["c2"]), edge(refs["c2"], refs["h1"], "REFUTES"),
                edge(refs["topology"], refs["h1"], "GROUNDS"),
            ])
        if turn == 5:
            refs["c1"] = next(
                node["ref"]
                for node in nodes.values()
                if node.get("statement") == "The interface reports a local IP prefix."
            )
            assert {node["kind"] for node in nodes.values()} == {"evidence", "claim", "hypothesis"}
            refs["c2"] = next(
                node["ref"]
                for node in nodes.values()
                if node.get("statement") == "The interface could participate in local forwarding."
            )
            assert refs["topology"] not in nodes
            assert nodes[refs["h1"]]["status"] == "UNASSESSED"
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does the interface state explain the symptom?",
                        "related_hypotheses": [refs["h1"]],
                    },
                    "targets": [{"device": "CE"}],
                    "cli_reads": [{"device": "CE", "command": command}],
                },
            )
        if turn == 6:
            assert [
                (row["producer"]["role"], row["status"]) for row in nodes[refs["c1"]]["evaluations"]
            ] == [
                ("diagnosis.general", "PROVISIONAL"),
                ("diagnosis.verifier", "UNDETERMINED"),
            ]
            assert nodes[refs["h1"]]["status"] == "UNASSESSED"
            return tools_reply(
                "revise_hypothesis",
                {
                    "ref": refs["h1"],
                    "rationale": "Use the observed prefix as a limited basis.",
                    "status": "PROVISIONAL",
                    "basis_refs": [refs["c1"]],
                },
            )
        if phase == "cycle_a_b":
            refs["cycle_a"] = next(node["ref"] for node in nodes.values()
                                   if node.get("statement") == "One ungrounded proposition.")
            refs["cycle_b"] = next(node["ref"] for node in nodes.values()
                                   if node.get("statement") == "A second ungrounded proposition.")
            # The valid reference cycle alone does not provide evidence.
            return commit(relations=[edge(refs["cycle_a"], refs["cycle_b"], "GROUNDS"),
                                     edge(refs["cycle_b"], refs["cycle_a"], "GROUNDS")])
        if phase == "cycle_evaluation":
            snapshots["cycle"] = graph
            return commit(claims=[{"ref": refs["cycle_a"], "status": "SUPPORTED",
                                  "rationale": "A circuit is not evidence.", "basis_refs": [refs["cycle_b"]]}])
        if turn == 7:
            assert (
                nodes[refs["h1"]]["version"] == 1 and nodes[refs["h1"]]["status"] == "PROVISIONAL"
            )
            assert len(graph["relations"]) == 7
            assert (
                payload["context_pack"]["conclusion_readiness"][refs["h1"]]["e_gate"]
                != "SATISFIED"
            )
            return commit(claims=[
                {"statement": "One ungrounded proposition."},
                {"statement": "A second ungrounded proposition."},
            ])
        if turn == 8:
            assert payload["admission_feedback"]["code"] == "COGNITION_EVIDENCE_REQUIRED"
            assert graph == snapshots["cycle"]
            return commit(relations=[edge(refs["topology"], refs["c1"])])
        if turn == 9:
            assert payload["admission_feedback"]["code"] == "STRUCTURE_NO_DIRECTIONAL_BASIS"
            return commit(relations=[edge(refs["c1"], refs["e25"])])
        if turn == 10:
            assert payload["admission_feedback"]["code"] == "COGNITION_TARGET_WRONG_TYPE"
            return commit(
                claims=[{"ref": refs["c1"], "statement": "The interface has a new configuration."}]
            )
        if turn == 11:
            assert nodes[refs["c1"]]["version"] == 2 and not nodes[refs["c1"]]["evaluations"]
            assert nodes[refs["h1"]]["status"] == "UNASSESSED"
            return tools_reply(
                "revise_hypothesis",
                {
                    "ref": refs["h1"],
                    "mechanism": "An interface filtering policy affects forwarding.",
                },
            )
        if phase == "topology_ground":
            return commit(relations=[edge(refs["other_topology"], refs["c1"], "GROUNDS")])
        if turn == 12:
            assert nodes[refs["h1"]]["version"] == 2
            assert all(row["target"]["ref"] != refs["h1"] for row in graph["relations"])
            return commit(
                claims=[
                    {
                        "ref": refs["c2"],
                        "status": "UNDETERMINED",
                        "rationale": "The current configuration leaves this condition unresolved.",
                    }
                ],
            )
        if turn == 13:
            assert len(nodes[refs["c2"]]["evaluations"]) == 1 and len(graph["relations"]) == 3
            return tools_reply(
                "propose_hypotheses",
                {
                    "hypotheses": [
                        {
                            "mechanism": "A candidate within scope.",
                            "rationale": "Candidate for comparison.",
                            "fault_targets": ["CE"],
                        },
                        {
                            "mechanism": "A candidate outside attribution scope.",
                            "rationale": "Disallowed target.",
                            "fault_targets": ["ISP"],
                        },
                    ]
                },
            )
        if turn == 14:
            assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
            assert sum(node["kind"] == "hypothesis" for node in nodes.values()) == 2
            return commit(relations=[edge(foreign, refs["c1"])])
        if turn == 15:
            assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_FOUND"
            with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                tx.append_invalidation(
                    "case:p01",
                    EvidenceInvalidation(
                        evidence_id=refs["e25"],
                        kind=InvalidationKind.RELIABILITY,
                        reason="Fixture withdraws the captured fact.",
                        recorded_at=datetime.now(UTC),
                    ),
                )
            return commit(relations=[edge(refs["e25"], refs["c1"])])
        assert turn == 16
        assert payload["admission_feedback"]["code"] == "EVIDENCE_STALE"
        return tools_reply(
            "abstain", {"reason": "The mechanism still needs independent verification."}
        )

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        provider,
        excluded_fault_targets=("ISP",),
        **options,
    )
    (tmp_path / "c2-gda-wire.json").write_text(json.dumps(turns, indent=2))
    (tmp_path / "c2-hva-wire.json").write_text(json.dumps(verifier, indent=2))
    (tmp_path / "c2-events.json").write_text(json.dumps(result.diagnosis_trace, indent=2))
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len(captures) == 2 and len(turns) == 20 and len(verifier) == 5
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
        [observation] = tx.observations(result.case_id)
        assert len(tx.evidence(result.case_id, include_invalid=True)) == 31
    assert persisted == tuple(result.diagnosis_trace)
    cognition = events(result, "cognition_committed")
    assert len(cognition) == 12
    assert (
        cognition[3]["producer"]["assignment_ref"]
        == events(result, "verification_started")[0]["assignment_ref"]
    )
    assert len(cognition[2]["relations"]) == 5
    assert "accepted_assessments" not in events(result, "verification_report")[0]
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(
            lab_name="offline",
            docker_endpoint="unused",
            docker_cli="/unavailable-device-transport",
        ),
        domain_store=SQLiteDomainStore(store.path, read_only=True),
        allow_model_raw_output=True,
    )
    current = await restarted.recover_diagnosis(
        result.case_id,
        current_epochs=ContextEpochs(
            config_epoch=observation.payload["config_epoch"],
            state_epoch=observation.payload["state_epoch"],
        ),
    )
    restored = current["current_epistemic"]["cognition_graph"]
    assert restored == result.context_pack.cognition_graph
    assert len(restored["relations"]) == 3
    assert all(row["relation"] == "GROUNDS" for row in restored["relations"])
