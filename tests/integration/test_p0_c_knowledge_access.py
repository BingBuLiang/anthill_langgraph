"""Offline replay of the Run03 capture through the production SDK and Host."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
import test_runtime_p01 as runtime

from gda_fixtures import sdk_feedback

from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CONFIG_CAPTURE, CTBenchEnvironment

DEVICE = "CORE_SW_01"
COMMAND = "display current-configuration interface Vlanif120"
DIGEST = "44ac0dc8b0975957af2a3c76f060a9897364962d9faa1b09c380800b57441238"
CAPTURE = Path(__file__).parents[1] / "fixtures" / "run03_vlanif120.stdout"


@pytest.mark.parametrize("read_by_gda", [True, False], ids=["read", "unread"])
async def test_run03_capture_cue_dispatches_independent_hva(tmp_path, monkeypatch, read_by_gda):
    raw = CAPTURE.read_bytes()
    assert (len(raw), sha256(raw).hexdigest()) == (217, DIGEST)
    reads, gda, hva, errors = [], [], [], []
    refs = {}

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {
                    "status": "success", "question_id": 1, "devices": [DEVICE], "device_count": 1,
                }
            else:
                assert payload["command"] == CONFIG_CAPTURE
                reads.append(payload["command"])
                body = {"status": "success", "device_name": DEVICE,
                        "command_executed": CONFIG_CAPTURE, "result": raw.decode()}
            return HTTPReply(200, json.dumps(body).encode())

    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {DEVICE: (COMMAND,)},
    ))

    def inspect(ref):
        return runtime.tools_reply("look", {
            "request": {"operation": "inspect", "ref": ref},
        })

    def claim(ref, statement):
        return runtime.tools_reply("claim", {"claims": [{
            "statement": statement, "basis_refs": [ref],
        }]})

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "Check Vlanif120",
                                       "object_hints": [DEVICE]}]},
                "seed_hints": [DEVICE],
            })
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            (tmp_path / f"hva-{len(hva)}.json").write_bytes(request.content)
            assert payload["goal"]["reference_cues"] == [refs["capture"]]
            assert payload["goal"]["evidence_refs"] == []
            [window] = payload["evidence_working_set"]
            assert window["text"].encode() == raw
            assert window["blob_digest"] == DIGEST
            assert window["capture_ref"] == refs["capture"]
            refs["hva_window"] = window
            return runtime.tools_reply("report", {
                "status": "UNDETERMINED",
                "rationale": "The archived configuration identifies local settings. The peer "
                             "and the live behavior remain unobserved.",
                "basis_refs": [window["evidence_ref"]],
            })
        gda.append(payload)
        step = len(gda)
        (tmp_path / f"gda-{step}.json").write_bytes(request.content)
        pack = payload["context_pack"]
        if step == 1:
            return runtime.tools_reply("observe", {
                "device": DEVICE, "command": COMMAND, "purpose": "Capture local interface settings.",
            })
        if step == 2:
            raw_row = next(row for row in pack["evidence_catalog"] if row["content_kind"] == "RAW_CAPTURE")
            refs["capture"] = raw_row["capture_ref"]
            normalized = [
                row for row in pack["evidence_catalog"]
                if row["content_kind"] == "FACT_LOCATOR" and row["observation_id"] == refs["capture"]
            ]
            assert normalized
            refs["normalized"] = normalized[0]["evidence_id"]
            return runtime.tools_reply("look", {
                "request": {"operation": "list_observations"},
            })
        if step == 3:
            [row] = pack["evidence_access_feedback"]["observations"]
            assert row["capture_ref"] == refs["capture"]
            assert not payload.get("evidence_working_set")
            if read_by_gda:
                return inspect(refs["capture"])
        if read_by_gda and step == 4:
            [window] = payload["evidence_working_set"]
            refs["gda_window"] = window
            assert window["text"].encode() == raw and window["blob_digest"] == DIGEST
            return inspect(window["evidence_ref"])
        if read_by_gda and step == 5:
            [window] = payload["evidence_working_set"]
            assert window["evidence_ref"] == refs["gda_window"]["evidence_ref"]
        if step == (5 if read_by_gda else 3):
            return runtime.tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The local interface configuration may account for the reported behavior.",
                "rationale": "Check the archived settings independently.", "fault_targets": [DEVICE],
            }]})
        if step == (6 if read_by_gda else 4):
            return claim(refs["normalized"], "Attempt to cite an unread normalized fact.")
        if step == (7 if read_by_gda else 5):
            assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
            assert not payload.get("evidence_working_set")
            if read_by_gda:
                return claim(refs["gda_window"]["evidence_ref"], "The local interface has a VRRP priority.")
        if step == (8 if read_by_gda else 5):
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            refs["hypothesis"] = hypothesis["ref"]
            verify = next(row["function"] for row in wire["tools"] if row["function"]["name"] == "verify")
            assert "evidence_refs" not in verify["parameters"]["properties"]
            assert "reference_cues" in verify["parameters"]["properties"]
            return runtime.tools_reply("verify", {
                "coverage": "full_mechanism", "target_hypotheses": [hypothesis["version_ref"]],
                "question": "Does the local configuration explain the appearance?",
                "rationale": "Compare the candidate with independent material.", "focus": [DEVICE],
                "reference_cues": ["obs:unavailable", refs["capture"]],
            })
        assert payload["feedback"]["status"] == "UNDETERMINED"
        receipt = next(iter(sdk_feedback(messages).values()))
        assert [warning["field_path"] for warning in receipt["warnings"]] == ["reference_cues[0]"]
        assert "obs:unavailable" not in json.dumps(receipt)
        return runtime.tools_reply("respond", {"decision": "abstain", "reason": "The archived capture leaves the mechanism unresolved."})

    def provider(request):
        try:
            return handle(request)
        except Exception as error:
            errors.append(error)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(DEVICE,), operations={READ_CLI},
        question="Investigate the local Vlanif120 appearance on CORE_SW_01.",
    )
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert reads == [CONFIG_CAPTURE] and len(hva) == 1
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    def payloads(kind):
        return [row["payload"] for row in journal if row["kind"] == kind]

    [assignment] = payloads("verification_assignment")
    assert assignment["cli_capture_commands"] == {DEVICE: {COMMAND: "ARCHIVE"}}
    assert assignment["goal"]["reference_cues"] == [refs["capture"]]
    assert assignment["goal"]["hypothesis_bindings"] == [{"ref": refs["hypothesis"], "version": 1}]
    assert assignment["goal"]["evidence_refs"] == []
    [start] = payloads("verification_started")
    assert start["assignment_ref"] == assignment["assignment_ref"]
    deliveries = [row for row in payloads("evidence_window_delivered") if row["blob_digest"] == DIGEST]
    [own] = [row for row in deliveries if row["actor"] == assignment["assignment_ref"]]
    parent = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert bool(parent) == read_by_gda
    assert {row["evidence_ref"] for row in deliveries} == {own["evidence_ref"]}
    assert all(row["receipt_id"] != own["receipt_id"] for row in parent)
    assert {row["observation_id"] for row in deliveries} == {refs["capture"]}
    assert (own["start_byte"], own["end_byte"], own["slice_digest"]) == (0, 217, DIGEST)
    [report] = payloads("verification_report")
    assert report["assignment_ref"] == own["actor"]
    assert report["agent_reported"] and report["execution_outcome"] == "COMPLETED"
    assert report["conclusion"] == "UNDETERMINED" and report["span_refs"] == [own["evidence_ref"]]
    assert payloads("verification_report_delivered")[0]["report_ref"] == report["report_ref"]
    commits = [row for row in payloads("cognition_committed") if row["claims"]]
    assert bool(commits) == read_by_gda
    if commits:
        assert commits[0]["relations"][0]["source"]["ref"] == own["evidence_ref"]


@pytest.mark.parametrize("mode", ["folded-v1", "changed-versions", "first-v2"])
async def test_sdk_binds_only_delivered_hypothesis_versions(tmp_path, monkeypatch, mode):
    folded_only = mode == "folded-v1"
    gda, hva, errors = [], [], []
    refs = {}
    model_input = runtime.DiagnosisContextProjector.model_input

    def fold(instance, context):
        view = model_input(instance, context)
        if len(gda) in ({3, 4, 5} if folded_only else {3, 5}):
            view.pop("epistemic_state", None)
            if not (folded_only and len(gda) == 4):
                view.pop("cognition_graph", None)
        return view

    monkeypatch.setattr(runtime.DiagnosisContextProjector, "model_input", fold)

    def locate(*refs):
        return runtime.tools_reply("look", {"request": (
            {"operation": "get_cognition_graph", "refs": list(refs)}
            if refs else {"operation": "list_observations"}
        )})

    def verify(ref):
        return runtime.tools_reply("verify", {
            "coverage": "full_mechanism", "target_hypotheses": [ref],
            "question": "Does this route mechanism explain the symptom?",
            "rationale": "Check independently.", "focus": ["CE", {"device": "CE", **runtime.ROUTE_SCOPE, "prefix": runtime.PREFIX}],
        })

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            return runtime.tools_reply("report", {
                "status": "UNDETERMINED", "rationale": "The observation is inconclusive.",
            })
        gda.append(payload)
        step = len(gda)
        (tmp_path / f"gda-{step}.json").write_bytes(request.content)
        pack = payload["context_pack"]
        if step == 1:
            return runtime.tools_reply("observe", runtime.READ_ROUTE)
        if step == 2:
            return runtime.tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The original mechanism involves an absent route.",
                "rationale": "Evaluate route presence.", "fault_targets": ["CE"],
            }]})
        if step == 3:
            [row] = pack["epistemic_state"]["hypotheses"]
            refs.update(h=row["ref"], v1=row["version_ref"])
            if folded_only:
                return locate()
            return runtime.tools_reply("revise", {
                "ref": row["version_ref"], "mechanism": "The revised mechanism involves route preference.",
            })
        if step == 4:
            assert "route preference" not in json.dumps(pack)
            assert "epistemic_state" not in pack
            if folded_only:
                return runtime.tools_reply("claim", {
                    "claims": [{"statement": "Route presence is relevant."}],
                })
            return verify(refs["h"])
        if folded_only:
            if step == 5:
                assert "epistemic_state" not in pack
                [claim_ref] = next(iter(sdk_feedback(messages).values()))["created_refs"]
                return runtime.tools_reply("relate", {"relations": [{
                    "source_ref": claim_ref, "target_ref": refs["h"], "relation": "GROUNDS",
                }]})
            if step == 6:
                return verify(refs["h"])
            assert step == 7 and payload["feedback"]["status"] == "UNDETERMINED"
        elif step == 5:
            assert payload["admission_feedback"]["code"] == "HYPOTHESIS_STALE"
            assert not hva
            [row] = pack["epistemic_state"]["hypotheses"]
            refs["v2"] = row["version_ref"]
            assert row["mechanism_version"] == 2 and refs["v2"] != refs["v1"]
            return verify(row["version_ref"]) if mode == "first-v2" else locate()
        elif mode == "first-v2":
            assert step == 6 and payload["feedback"]["status"] == "UNDETERMINED"
        elif step == 6:
            assert "epistemic_state" not in pack
            return verify(refs["h"])
        elif step == 7:
            assert payload["admission_feedback"]["code"] == "HYPOTHESIS_AMBIGUOUS"
            return locate(refs["v1"])
        elif step == 8:
            results = list(sdk_feedback(messages).values())
            feedback = pack.get("evidence_access_feedback") or next(
                row["evidence_access_feedback"] for row in results if "evidence_access_feedback" in row
            )
            [historical] = feedback["cognition_graph"]["nodes"]
            assert historical["historical"] and historical["version_ref"] == refs["v1"]
            assert historical["mechanism"] == "The original mechanism involves an absent route."
            return runtime.tools_reply("revise", {
                "ref": refs["v1"], "rationale": "This update must not bind to the new mechanism.",
            })
        elif step == 9:
            assert payload["admission_feedback"]["code"] == "HYPOTHESIS_STALE"
            [current] = pack["epistemic_state"]["hypotheses"]
            assert current["version_ref"] == refs["v2"]
            return verify(current["version_ref"])
        else:
            assert step == 10 and payload["feedback"]["status"] == "UNDETERMINED"
        return runtime.tools_reply("respond", {"decision": "abstain", "reason": "The fixture has no conclusive mechanism."})

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert len(hva) == 1
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
    [assignment] = [row["payload"] for row in journal if row["kind"] == "verification_assignment"]
    expected = 1 if folded_only else 2
    assert assignment["goal"]["hypothesis_bindings"] == [{"ref": refs["h"], "version": expected}]
    assert assignment["goal"]["mechanism_version"] == expected
    if folded_only:
        assert any(
            relation["target"] == {"ref": refs["h"], "version": 1}
            for row in journal if row["kind"] == "cognition_committed"
            for relation in row["payload"]["relations"]
        )


async def test_native_batch_keeps_candidate_when_a_sibling_call_is_invalid(tmp_path, monkeypatch):
    steps = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        steps.append(wire)
        if len(steps) == 1:
            return runtime.tools_reply("claim", {"claims": [{"ref": "local:model-id"}]}, (
                "hypothesize", {"hypotheses": [{
                    "mechanism": "A routing rule might reject the route.",
                    "rationale": "Route absence has multiple possible explanations.",
                    "fault_targets": ["CE"],
                }]},
            ))
        return runtime.tools_reply("respond", {"decision": "abstain", "reason": "The mechanism remains untested."})

    result, store = await runtime.run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status == CaseStatus.ABSTAINED
    feedback = sdk_feedback(steps[1]["messages"])
    assert feedback["call-0"]["code"] == "FORMAL_REF_REQUIRED"
    [ref] = feedback["call-1"]["created_refs"]
    assert ref.startswith("hyp:")
    with store.transaction(write=False) as tx:
        [commit] = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                    if event["kind"] == "cognition_committed"]
    assert [row["ref"] for row in commit["hypotheses"]] == [ref]
    assert commit["claims"] == []
