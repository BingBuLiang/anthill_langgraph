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
        return runtime.tools_reply("respond", {"decision": "abstain", "summary": "The mechanism remains untested."})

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
