"""Exercise settlement recovery and rejection against the production action space."""

from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime_fixture
from test_p3_s5_verification import working_windows
from test_r1_multihop_integration import COMMAND, SEED, _checked_wire, _environment, _observe
from test_runtime_p01 import events, run_case, tools_reply

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI


RAW = "S* 0.0.0.0/0 [1/0] via 192.0.2.1\n"


@pytest.mark.parametrize("scenario,access_budget", [
    ("recovery", 24), ("oversize_corrected", 24), ("missing_basis", 24),
    ("visible", 24), ("access_exhausted", 2),
])
async def test_settlement_uses_receiver_coverage_and_real_remaining_budget(
    tmp_path, monkeypatch, scenario, access_budget,
):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: RAW}))
    initial_selection = EvidenceAccess.select_working_set
    delivered = {}
    folded = False
    settlement_turns = 0
    from anthill.case.orchestration.progress import ProgressAndStallTracker
    monkeypatch.setattr(ProgressAndStallTracker, "required_stop",
                        lambda _: "INVESTIGATION_BUDGET_EXHAUSTED" if gda_turns >= 4 else None)
    gda_turns = 0
    native_correction_seen = False

    def fold_at_settlement(access, feedbacks, **kwargs):
        nonlocal folded
        if kwargs.get("confirmed_only") and not folded and scenario not in {"visible", "oversize_corrected"}:
            # Force presentation pressure on the already delivered window.
            # Its durable source and exact receipt must remain intact.
            assert delivered["evidence_ref"]
            folded = True
            cap = access.raw_turn_bytes
            access.raw_turn_bytes = 0
            try:
                return initial_selection(access, feedbacks, **kwargs)
            finally:
                access.raw_turn_bytes = cap
        return initial_selection(access, feedbacks, **kwargs)

    monkeypatch.setattr(EvidenceAccess, "select_working_set", fold_at_settlement)

    def provider(_, payload):
        nonlocal gda_turns, settlement_turns, native_correction_seen
        gda_turns += 1
        if gda_turns == 1:
            return tools_reply(*_observe(SEED))
        if not delivered:
            [window] = working_windows(payload, COMMAND)
            delivered.update(window)
        oid = delivered["ref"]
        search = ("look", {"request": {"operation": "search", "observation_ids": [oid], "query": "114.114"}})
        if not payload["required_stop"]:
            return tools_reply(*search)
        settlement_turns += 1
        assert payload["required_stop"] == "INVESTIGATION_BUDGET_EXHAUSTED"
        assert not set(payload["available_tools"]) & {"observe", "verify", "request_scope", "hypothesize", "explore"}
        policy = payload["settlement"]
        if scenario in {"visible", "access_exhausted"}:
            assert payload["available_tools"] == ["respond"]
            assert "call look" not in payload["required_next_action"]
            return tools_reply("respond", {"decision": "abstain", "summary": "Fault mechanism remains unknown."})
        if scenario == "recovery" and settlement_turns == 1:
            assert "look" in payload["available_tools"] and policy["response_correction_available"]
            assert not material_ranges(payload)
            assert {"observation_id": oid, "byte_range": [0, len(RAW)]} in policy["restore_options"]
            return tools_reply("look", {"request": {
                "operation": "restore", "observation_ids": [oid], "stream": "stdout",
                "byte_range": [0, len(RAW)],
            }})
        if scenario == "oversize_corrected" and settlement_turns == 1:
            assert policy["response_correction_available"]
            assert payload["available_tools"] == ["respond"]
            return tools_reply("respond", {
                "decision": "partial", "summary": "x" * 1603,
                "unresolved": ["The next hop's forwarding."], "basis": [delivered["evidence_ref"]],
            })
        if scenario == "missing_basis":
            assert settlement_turns in {1, 2}
            if settlement_turns == 2:
                assert payload["admission_feedback"]["code"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
                assert payload["available_tools"] == ["respond"] and policy["correction_turn"]
            return tools_reply("respond", {
                "decision": "partial", "summary": "A finding without a legal source.",
                "unresolved": ["The forwarding cause."],
            })
        if scenario == "oversize_corrected":
            assert settlement_turns == 2 and policy["correction_turn"]
            issue = payload["admission_correction"]["detail"][0]
            assert "summary" in issue["field_path"] and "1600" in str(issue)
            native_correction_seen = True
        assert payload["available_tools"] == ["respond"]
        [restored] = working_windows(payload, COMMAND)
        assert restored["text"] == RAW and restored["evidence_ref"] == delivered["evidence_ref"]
        return tools_reply("respond", {
            "decision": "partial", "summary": "The observed local table contains a candidate default route.",
            "unresolved": ["Whether the next hop forwards the affected traffic."],
            "basis": [restored["evidence_ref"]],
        })

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, operations={READ_CLI}, devices=(SEED,),
        question=f"Can {SEED} reach the service?", scoping_limits=ScopingLimits(max_calls=0, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 24, BudgetResource.EVIDENCE_ACCESS: access_budget},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.termination["trigger"] == "INVESTIGATION_BUDGET_EXHAUSTED"
    if scenario == "missing_basis":
        assert result.status.value == "STOPPED" and not result.diagnostic_decision
        assert not result.diagnosis_result
    else:
        assert result.diagnostic_decision == ("abstain" if scenario in {"visible", "access_exhausted"} else "partial")
    assert settlement_turns == (1 if scenario in {"visible", "access_exhausted"} else 2)
    assert native_correction_seen == (scenario == "oversize_corrected")
    assert len(events(result, "diagnosis_read")) == 1
    assert not events(result, "verification_started")
    queries = events(result, "evidence_access")
    assert all(row["tool_call_id"] for row in queries)
    restores = [row for row in queries if row["operation"] == "restore"]
    if scenario == "recovery":
        [restore] = restores
        assert restore["status"] == "OK" and restore["usage"]["ARCHIVE_SCAN_BYTES"] == len(RAW)
        [basis] = result.diagnosis_result.basis_bindings
        assert basis.reference == stored_material(store, result.case_id)[delivered["evidence_ref"]]
    else:
        assert not restores
