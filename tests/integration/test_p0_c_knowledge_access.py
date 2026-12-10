"""Independent sibling action admission through the production SDK and Host."""

import json
import test_runtime_p01 as runtime

from test_realignment_p2_native_history import _verify_private_frame

from anthill.contracts.enums import CaseStatus


async def test_native_batch_keeps_candidate_when_a_sibling_call_is_invalid(tmp_path, monkeypatch):
    steps = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        steps.append(wire)
        if len(steps) == 1:
            return runtime.tools_reply("relate", {"relations": [{
                "source_ref": "span:test",
                "target_ref": "local:model-id",
                "relation": "GROUNDS",
            }]}, (
                "hypothesize", {"hypotheses": [{
                    "mechanism": "A routing rule might reject the route.",
                    "rationale": "Route absence has multiple possible explanations.",
                    "fault_targets": ["CE"],
                }]},
            ))
        return runtime.tools_reply("respond", {"decision": "abstain", "summary": "The mechanism remains untested."})

    result, store = await runtime.run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status == CaseStatus.ABSTAINED
    outbound = steps[1]["messages"]
    assert not any(row["role"] in {"assistant", "tool"} for row in outbound)
    assert "span:test" not in json.dumps(outbound)
    workbench = json.loads(outbound[-1]["content"])
    assert workbench["withheld_tool_rejections"] == [
        {"submission_index": 0, "status": "REJECTED", "code": "FORMAL_REF_REQUIRED"},
    ]
    [ref] = workbench["committed_hypothesis_refs"]
    assert ref.startswith("hyp:")
    frames = {
        frame["payload"]["tool_call_id"]: json.loads(frame["payload"]["content"])
        for entry in runtime.events(result, "diagnosis_interaction_tool_outcome")
        if (frame := _verify_private_frame(tmp_path / "p01.db", entry))
        and entry["invocation"] == "diagnosis:0"
    }
    assert frames["call-0"]["code"] == "FORMAL_REF_REQUIRED"
    assert frames["call-1"]["created_refs"] == [ref]
    with store.transaction(write=False) as tx:
        [commit] = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                    if event["kind"] == "cognition_committed"]
    assert [row["ref"] for row in commit["hypotheses"]] == [ref]
    assert commit["claims"] == []
