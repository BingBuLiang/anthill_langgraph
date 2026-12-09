"""Exercise settlement recovery and rejection against the production action space."""

import pytest
import test_runtime_p01 as runtime_fixture
from test_p3_s5_verification import working_windows
from test_r1_multihop_integration import COMMAND, SEED, _checked_wire, _environment, _observe
from test_runtime_p01 import events, run_case, tools_reply

from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI


RAW = "S* 0.0.0.0/0 [1/0] via 192.0.2.1\n"


@pytest.mark.parametrize("access_budget", [24, 4])
async def test_settlement_uses_receiver_coverage_and_real_remaining_budget(tmp_path, monkeypatch, access_budget):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: RAW}))
    initial_selection = EvidenceAccess.select_working_set
    delivered = {}
    folded = False
    settlement_turns = 0
    gda_turns = 0

    def fold_at_settlement(access, feedbacks, **kwargs):
        nonlocal folded
        if kwargs.get("confirmed_only") and not folded:
            # Force presentation pressure on the already delivered window.
            # Its durable source and exact receipt must remain intact.
            access.fold_committed_windows([delivered["evidence_ref"]])
            folded = True
        return initial_selection(access, feedbacks, **kwargs)

    monkeypatch.setattr(EvidenceAccess, "select_working_set", fold_at_settlement)

    def provider(_, payload):
        nonlocal gda_turns, settlement_turns
        gda_turns += 1
        if gda_turns == 1:
            return tools_reply(*_observe(SEED))
        if not delivered:
            [window] = working_windows(payload, COMMAND)
            delivered.update(window)
        oid = delivered["observation_id"]
        search = ("look", {"request": {"operation": "search", "observation_ids": [oid], "query": "114.114"}})
        if not payload["required_stop"]:
            return tools_reply(*search)
        settlement_turns += 1
        assert payload["required_stop"] == "NO_PROGRESS"
        assert not set(payload["available_tools"]) & {"observe", "verify", "request_scope", "hypothesize", "explore"}
        if access_budget == 4:
            assert payload["available_tools"] == ["respond"]
            assert "call look" not in payload["required_next_action"]
            return tools_reply("respond", {"decision": "abstain", "summary": "Fault mechanism remains unknown."})
        if settlement_turns == 1:
            assert not payload.get("evidence_working_set")
            return tools_reply("respond", {
                "decision": "partial", "summary": "A useful finding needs a legal source.",
                "unresolved": ["The forwarding cause."],
            })
        if settlement_turns == 2:
            feedback = payload["admission_feedback"]
            assert feedback["code"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
            assert "call look" in feedback["resubmission"] and "abstain" in feedback["resubmission"]
            return tools_reply(*search)
        restore = {"operation": "restore", "observation_ids": [oid], "stream": "stdout"}
        if settlement_turns == 3:
            assert payload["admission_feedback"]["code"] == "SETTLEMENT_RESTORE_REQUIRES_EXACT_RANGE"
            return tools_reply("look", {"request": {**restore, "byte_range": [0, len(RAW) + 1]}})
        if settlement_turns == 4:
            assert payload["admission_feedback"]["code"] == "SETTLEMENT_RANGE_NOT_DELIVERED"
            return tools_reply("look", {"request": {**restore, "byte_range": [0, len(RAW)]}})
        [restored] = working_windows(payload, COMMAND)
        assert restored["text"] == RAW and restored["evidence_ref"] == delivered["evidence_ref"]
        return tools_reply("respond", {
            "decision": "partial", "summary": "The observed local table contains a candidate default route.",
            "unresolved": ["Whether the next hop forwards the affected traffic."],
            "basis": [restored["evidence_ref"]],
        })

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, _ = await run_case(
        tmp_path, monkeypatch, dispatch, operations={READ_CLI}, devices=(SEED,),
        question=f"Can {SEED} reach the service?", scoping_limits=ScopingLimits(max_calls=0, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 24, BudgetResource.EVIDENCE_ACCESS: access_budget},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.termination["trigger"] == "NO_PROGRESS"
    assert result.diagnostic_decision == ("abstain" if access_budget == 4 else "partial")
    assert settlement_turns == (1 if access_budget == 4 else 5)
    assert len(events(result, "diagnosis_read")) == 1
    assert not events(result, "verification_started")
    queries = events(result, "evidence_access")
    assert all(row["tool_call_id"] for row in queries)
    if access_budget != 4:
        [restore] = [row for row in queries if row["operation"] == "restore"]
        assert restore["status"] == "OK" and restore["usage"]["ARCHIVE_SCAN_BYTES"] == len(RAW)
        [basis] = result.diagnosis_result.basis_bindings
        assert basis.reference == delivered["evidence_ref"]
