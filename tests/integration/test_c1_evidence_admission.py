"""Exercise GDA citation authority through the SDK, Case Host, and SQLite."""

import json
from datetime import UTC, datetime

import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind


async def test_delivered_evidence_outside_projection_can_ground_hypothesis(tmp_path, monkeypatch):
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
                body = {"status": "success", "question_id": 1, "devices": ["CE", "ISP"],
                        "device_count": 2}
            else:
                assert payload["command"] == command
                captures.append(command)
                body = {"status": "success", "device_name": "CE", "command_executed": command,
                        "result": stdout}
            return HTTPReply(200, json.dumps(body).encode())

    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {"CE": (command,), "ISP": (command,)},
    ))

    def scoping_reply(messages):
        pack = json.loads(messages[-1]["content"])["context_pack"]
        if not pack.get("observation_summary"):
            return tools_reply("read_cli", {
                "device": "CE", "command": command, "purpose": "Observe synthetic interfaces.",
            })
        return tools_reply("return_result", {"unresolved": ["Correlate interface state with the symptom."]})

    def foreign_provider(request):
        wire = json.loads(request.content)
        return scoping_reply(wire["messages"]) if "tools" in wire else completion(content=SCOPING)

    options = {
        "devices": ("CE", "ISP"), "operations": {READ_CLI},
        "scoping_limits": ScopingLimits(max_calls=3, case_reserve=()),
        "quotas": {
            BudgetResource.MODEL_RAW_BYTES: len(stdout.encode()),
            # This script adds an explicit HVA inspect round to the C1 replay.
            BudgetResource.LLM_CALL: 18,
        },
    }
    foreign_dir = tmp_path / "foreign"
    foreign_dir.mkdir()
    with monkeypatch.context() as foreign_patch:
        _, foreign_store = await run_case(
            foreign_dir, foreign_patch, foreign_provider,
            scoping_only=True, case_id="case:foreign", **options,
        )
    with foreign_store.transaction(write=False) as tx:
        foreign_ref = next(
            row.evidence_id for row in tx.evidence("case:foreign")
            if row.fact.get("kind") == "vrp_cli_topology"
        )

    requests = []
    verifier_requests = []
    errors = []
    refs = {}
    candidate = {
        "mechanism": "A local interface state may account for the symptom.",
        "rationale": "Evaluate the interface contribution.", "fault_targets": ["CE"],
    }

    def proposal(alias, ref):
        return candidate | {
            "ref": alias,
            "basis_refs": [ref],
        }

    def submit(*hypotheses):
        return tools_reply("propose_hypotheses", {"hypotheses": list(hypotheses)})

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        if messages[0]["content"].startswith("# Scoping Agent"):
            return scoping_reply(messages)
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier_requests.append(wire)
            assert all("fact" not in row for row in payload["context"].get("evidence_catalog", ()))
            if len(verifier_requests) == 1:
                assert not any(
                    row["evidence_id"] == refs["e25"] and row.get("fact")
                    for row in payload["context"].get("evidence_summary", [])
                )
                return tools_reply("report", {
                    "status": "SUPPORTED",
                    "rationale": "Try to cite a fact already seen by the parent.",
                    "basis_refs": [refs["e25"]],
                })
            if len(verifier_requests) == 2:
                assert "EVIDENCE_NOT_DELIVERED" in json.dumps(wire)
                return tools_reply("inspect_evidence", {
                    "request": {"operation": "inspect", "ref": refs["e25"]},
                })
            assert len(verifier_requests) == 3
            assert refs["e25"] in json.dumps(wire)
            return tools_reply("report", {
                "status": "SUPPORTED",
                "rationale": "The newly delivered normalized table entry reports the local interface.",
                "basis_refs": [refs["e25"]],
            })
        pack = payload["context_pack"]
        requests.append(wire)
        stage = len(requests)
        if stage in {1, 3}:
            (tmp_path / f"c1-gda-request-{stage}.json").write_bytes(request.content)
        assert not payload.get("evidence_working_set")
        projected = {row["evidence_id"] for row in pack["evidence_summary"]}
        assert not projected
        assert len(pack["evidence_catalog"]) == 24
        assert all("fact" not in row for row in pack["evidence_catalog"])
        if stage == 1:
            sources = {
                ref
                for node in pack["topology"]["nodes"]
                for origin in node.get("attribute_sources", {}).get(
                    node.get("same_attribute_sources_as", {}).get("reported_ip_prefix", "reported_ip_prefix"), []
                )
                for ref in origin["refs"]
            }
            locators = {row["evidence_id"] for row in pack["evidence_catalog"]
                        if row["content_kind"] == "FACT_LOCATOR"}
            refs["e25"] = min(sources & locators)
            return submit(proposal("local:undelivered", refs["e25"]))
        evidence = refs["e25"]
        assert evidence not in projected
        if stage == 2:
            assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
            return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": evidence}})
        if stage == 3:
            inspected = pack["evidence_access_feedback"]
            assert inspected["status"] == "OK" and inspected["active"]
            assert inspected["normalized_evidence"]["evidence_id"] == evidence
            fact = inspected["normalized_evidence"]["fact"]
            assert fact["attributes"]["reported_ip_prefix"]
            assert not any(row.get("fact") == fact for row in pack["evidence_summary"])
            return submit(proposal("local:grounded", evidence))
        if stage == 5:
            return tools_reply("relate", {"relations": [{
                "source_ref": evidence, "target_ref": refs["grounded"],
                "relation": "SUPPORTS", "reason": "The entry reports the matching interface state.",
            }]})
        if stage >= 6:
            stage -= 1
        if stage in {4, 5, 6, 7}:
            assert payload.get("admission_feedback") is None, payload["admission_feedback"]
        state = pack["epistemic_state"]
        if stage == 4:
            [grounded] = state["hypotheses"]
            refs["grounded"] = grounded["ref"]
            assert grounded["ref"].startswith("hyp:")
            assert not grounded.get("evidence_assessment")
            return tools_reply("claim", {"claims": [{
                "statement": "The interface table reports an IP prefix.", "status": "SUPPORTED",
                "rationale": "The delivered table entry shows its IP prefix.", "basis_refs": [evidence],
            }]})
        if stage == 5:
            graph = pack["cognition_graph"]
            assert any(row["relation"] == "SUPPORTS" and row["source"]["ref"] == evidence
                       and row["target"]["ref"] == refs["grounded"] for row in graph["relations"])
            return tools_reply("revise_hypothesis", {
                "ref": refs["grounded"], "rationale": "Recheck the same mechanism.",
            })
        if stage == 6:
            assert any(row["source"]["ref"] == evidence and row["target"]["ref"] == refs["grounded"]
                       for row in pack["cognition_graph"]["relations"])
            return submit(candidate | {"ref": "local:min"})
        if stage == 7:
            [minimal] = [row for row in state["hypotheses"] if row["ref"] != refs["grounded"]]
            refs["minimal"] = minimal["ref"]
            assert minimal["ref"].startswith("hyp:")
            assert minimal.get("evidence_assessment") is None
            assert not any(minimal.get(key) for key in (
                "supports", "conflicts", "basis_refs", "evidence_refs", "necessary_unknown_refs",
            ))
            assert not state.get("critical_unknowns")
            assert "verify" in {row["function"]["name"] for row in wire["tools"]}
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "Does the archived interface table answer the premise?",
                         "related_hypotheses": [refs["minimal"]]},
                "targets": [{"device": "CE"}],
                "cli_reads": [{"device": "CE", "command": command}],
            })
        assert {row["ref"] for row in state["hypotheses"]} == {refs["grounded"], refs["minimal"]}
        if stage == 8:
            return submit(proposal("local:valid-batch", evidence), proposal("local:foreign", foreign_ref))
        if stage == 9:
            assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_FOUND"
            assert payload["admission_feedback"]["invalid_refs"] == [foreign_ref]
            return submit(candidate | {"ref": "local:excluded", "fault_targets": ["ISP"]})
        if stage == 10:
            assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
            with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                tx.append_invalidation("case:p01", EvidenceInvalidation(
                    evidence_id=evidence, kind=InvalidationKind.RELIABILITY,
                    reason="Fixture records loss of source reliability.", recorded_at=datetime.now(UTC),
                ))
            return submit(proposal("local:stale", evidence))
        assert stage == 11
        assert payload["admission_feedback"]["code"] == "EVIDENCE_STALE"
        return tools_reply("abstain", {"reason": "Stop the controlled admission replay."})

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, excluded_fault_targets=("ISP",), **options,
    )
    (tmp_path / "c1-sdk-requests.json").write_text(json.dumps(requests, indent=2))
    (tmp_path / "c1-hva-requests.json").write_text(json.dumps(verifier_requests, indent=2))
    (tmp_path / "c1-events.json").write_text(json.dumps(result.diagnosis_trace, indent=2))
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len(captures) == 2
    assert len(verifier_requests) == 3
    [report] = events(result, "verification_report")
    assert "accepted_assessments" not in report
    assert report["coverage"] == "PREMISE_ONLY" and report["conclusion"] == "SUPPORTED"
    assert report["material"][0]["ref"] == refs["e25"]
    [handoff] = events(result, "scoping_result")
    assert handoff["outcome"] == "PARTIAL"
    assert {"lead_refs", "unresolved_need_refs"}.isdisjoint(handoff)
    assert all(
        not row["payload"].get("candidate_interpretations")
        for row in result.diagnosis_trace if row["kind"] == "scoping_turn"
    )
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
        assert len(tx.evidence(result.case_id, include_invalid=True)) == 31
    issues = [row["payload"]["admission_issue"] for row in persisted
              if row["kind"] == "diagnosis_turn_rejected"]
    assert [issue["code"] for issue in issues] == [
        "EVIDENCE_NOT_DELIVERED", "EVIDENCE_NOT_FOUND", "EXCLUDED_FAULT_TARGET", "EVIDENCE_STALE",
    ]
    assert all(issue["committed"] is False for issue in issues if "committed" in issue)
    updates = [event["payload"] for event in persisted if event["kind"] == "cognition_committed"]
    assert [[row["ref"] for row in update["hypotheses"]] for update in updates] == [
        [refs["grounded"]], [], [], [refs["grounded"]], [refs["minimal"]],
    ]
    assert updates[1]["evaluations"][0]["basis"][0]["ref"] == refs["e25"]
