"""Rebuild confirmed history using recorded SDK replies and read-only source archives."""

import json
from argparse import Namespace
from hashlib import sha256
from pathlib import Path

import pytest
from test_p3_s5_verification import claim, claim_rows, working_windows
from test_runtime_p01 import events

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.contracts.enums import BudgetResource
from anthill.case.orchestration.dynamic_scoping import INITIAL_SCOPING_LIMITS

ROOT = Path(__file__).resolve().parents[2]
ARCHIVES = ROOT / ".anthill/ctbench"
RUNS = {
    "q1": ("20261209-111337-Q1", 14, (8, 13, 14, 15)),
    "q37": ("20261209-111656-Q37", 13, (9, 12, 13, 14)),
}
CONFIG = "display current-configuration interface Vlanif120"
DEVICES = ("CORE_SW_01", "CORE_SW_02")
STATEMENT = "Both delivered interface configurations declare the same real IPv4 address."
GAP = "The exact effect on peer advertisement reception remains unresolved."


@pytest.fixture
def replay_scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))


def history(kind):
    slug, start, states = RUNS[kind]
    archive = ARCHIVES / slug
    if not (archive / "state.sqlite3").is_file():
        pytest.skip(f"Real history required at {archive}")
    return archive, start, states


@pytest.mark.parametrize(
    ("kind", "decision"), [("q1", "partial"), ("q1", "abstain"), ("q37", "partial"), ("q37", "abstain")]
)
async def test_latest_real_prefix_replays_through_host_and_continues(
    typed_archive_handoff, replay_scripts, tmp_path, kind, decision
):
    from ctbench_p1 import response
    from ctbench_p2_inputs import RecordedMaterialFixture, sdk_record, user_payload, window_key
    from run_p3_stabilization_replay import replay

    archive, start, states = history(kind)
    historical = json.loads((archive / f"{archive.name}.json").read_text())
    historical_case = historical["case_id"]
    old_db = archive / "state.sqlite3"
    old_sha = sha256(old_db.read_bytes()).hexdigest()
    source = RecordedMaterialFixture(old_db)
    with source.transaction(write=False) as tx:
        assert tx.get(historical_case).diagnosis_result.diagnostic_decision == "partial"
        old_events = tx.diagnosis_events(historical_case)
        old_windows = {
            event["payload"]["receipt_id"]
            for event in old_events
            if event["kind"] == "evidence_window_delivered"
        }
    snapshots = [user_payload(sdk_record(archive, index, "request")["body"]) for index in states]
    first, before, stalled, settlement = snapshots
    assert first["evidence_working_set"] and not first.get("committed_hypothesis_refs")
    assert before["context_pack"]["investigation_progress"]["consecutive_no_progress"] == 2
    assert stalled["replanning"] and "hypothesize" in stalled["available_tools"]
    assert stalled["context_pack"]["investigation_progress"]["consecutive_no_progress"] == 3
    assert settlement["required_stop"] == "NO_PROGRESS" and settlement["available_tools"] == [
        "look",
        "respond",
    ]
    for turn in snapshots:
        assert not turn["context_pack"].get("retained_spans")
        assert all(window["receipt_id"] in old_windows for window in turn["evidence_working_set"])

    # Keep the frozen historical Wire assertions above. R6 counts the objective
    # no-increment batches at shared response granularity, so Q1's real replanning
    # opportunity is now one request earlier on the same replayed input.
    if kind == "q1":
        start -= 1
    # The recorded GDA reads add device sources to a version pinned in the
    # HANDOFF. Preserve that negative case and use the same Scoping prefix
    # with one initial exposure and three no-progress searches for the positive verification control.
    stable = kind == "q1" and decision == "partial"
    if stable:
        start = 12
    candidate = None
    seen_replanning = False
    recorded_report = None
    hva_calls = 0
    scoped_configs = {}
    gda_receipts = set()

    def restored(device, payload):
        [capture] = [
            row
            for row in payload["context"]["materials"]
            if row["device"] == device and row["command"] == CONFIG
        ]
        return (
            "look",
            {
                "request": {
                    "operation": "restore",
                    "stream": "stdout",
                    "observation_ids": [capture["ref"]],
                }
            },
        )

    async def continue_case(request, sequence, trace):
        nonlocal candidate, seen_replanning, recorded_report, hva_calls
        wire = json.loads(request.content)
        payload = user_payload(wire)
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva_calls += 1
            if hva_calls < 3:
                if hva_calls == 2:
                    [window] = [
                        row
                        for row in working_windows(payload, CONFIG)
                        if row["device"] == DEVICES[0]
                    ]
                    scoped_configs[DEVICES[0]] = window
                actions = [restored(DEVICES[hva_calls - 1], payload)]
            elif hva_calls == 3:
                [window] = [
                    row for row in working_windows(payload, CONFIG) if row["device"] == DEVICES[1]
                ]
                scoped_configs[DEVICES[1]] = window
                assert all(row["source_ref"].removeprefix("receipt:") not in gda_receipts for row in scoped_configs.values())
                addresses = [
                    line.strip()
                    for row in scoped_configs.values()
                    for line in row["text"].splitlines()
                    if line.strip().startswith("ip address ")
                ]
                assert len(addresses) == 2 and len(set(addresses)) == 1
                actions = [
                    (
                        "claim",
                        {
                            "claims": [
                                claim(
                                    STATEMENT,
                                    basis=[row["evidence_ref"] for row in scoped_configs.values()],
                                    verdict="SUPPORTED",
                                    rationale="The two configured address statements match.",
                                )
                            ]
                        },
                    )
                ]
            else:
                source_ref = claim_rows(payload)[STATEMENT]["version_ref"]
                if hva_calls == 4:
                    actions = [
                        (
                            "relate",
                            {
                                "relations": [
                                    {
                                        "source_ref": source_ref,
                                        "target_ref": candidate,
                                        "relation": "SUPPORTS",
                                        "reason": "The configured addresses match as predicted.",
                                    }
                                ]
                            },
                        )
                    ]
                else:
                    assert hva_calls == 5
                    actions = [
                        (
                            "report",
                            {
                                "status": "PROVISIONAL",
                                "basis_refs": [source_ref],
                                "unresolved": [GAP],
                                "rationale": (
                                    "The duplicate setting is present. "
                                    "Advertisement handling is unresolved."
                                ),
                            },
                        )
                    ]
            return response(request, actions, sequence)

        view = payload["context_pack"]
        windows = material_ranges(payload)
        gda_receipts.update(row["source_ref"].removeprefix("receipt:") for row in windows)
        if stable and sequence < start:
            assert not payload["required_stop"] and not payload.get("replanning")
            [config] = [row for row in working_windows(payload, CONFIG) if row["device"] == DEVICES[0]]
            return response(request, [("look", {"request": {
                "operation": "search", "observation_ids": [config["ref"]],
                "query": "unrecorded-condition",
            }})], sequence)
        if sequence == start:
            assert not payload["required_stop"] and payload["replanning"]
            seen_replanning = True
            if kind == "q37":
                assert sorted(map(window_key, windows)) == sorted(
                    map(window_key, stalled["evidence_working_set"])
                )
            else:
                # SCP may keep distinct newly visible ranges instead of reproducing
                # the v1 eviction order. Check exact data, coverage and the two
                # necessary proven config windows used below.
                from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES

                by_source = {}
                for window in windows:
                    data = window["text"].encode()
                    assert len(data) == window["end_byte"] - window["start_byte"]
                    assert "slice_digest" not in window
                    by_source.setdefault((window["ref"], window["stream"]), []).append(
                        (window["start_byte"], window["end_byte"])
                    )
                assert all(left[1] <= right[0] for pieces in by_source.values()
                           for left, right in zip(sorted(pieces), sorted(pieces)[1:]))
                assert ROLE_RAW_TURN_BYTES["general"] is None
            assert not gda_receipts & old_windows
            hints = view["investigation_progress"]["conditional_paths"]
            assert any("use hypothesize" in path for path in hints)
            if kind == "q37":
                [route] = working_windows(payload, "ip route")[:1]
                action = (
                    "look",
                    {
                        "request": {
                            "operation": "search",
                            "observation_ids": [route["ref"]],
                            "query": "rc-no-such-route-sentinel",
                        }
                    },
                )
            else:
                configs = working_windows(payload, CONFIG)
                assert sorted(row["device"] for row in configs) == sorted(DEVICES)
                action = (
                    "hypothesize",
                    {
                        "hypotheses": [
                            {
                                "mechanism": (
                                    "Duplicate real interface addressing may interfere with "
                                    "peer advertisement handling."
                                ),
                                "rationale": (
                                    "Both interfaces have the same real address and report Master."
                                ),
                                "fault_targets": [DEVICES[0]],
                                "grounds": [row["evidence_ref"] for row in configs],
                            }
                        ]
                    },
                )
            return response(request, [action], sequence)

        if kind == "q37":
            assert payload["required_stop"] == "NO_PROGRESS"
            assert not {"observe", "hypothesize", "verify"}.intersection(payload["available_tools"])
            action = {
                "decision": "abstain",
                "summary": "The route mechanism remains insufficiently localized.",
            }
            if decision == "partial":
                [route] = [
                    row
                    for row in working_windows(payload, "ip route")
                    if row["device"] == "EMPLOYEE_WIFI_CLIENT02"
                ]
                assert "default via" in route["text"]
                action = {
                    "decision": "partial",
                    "summary": "The client has a default route. Next-hop forwarding remains open.",
                    "basis": [route["evidence_ref"]],
                    "unresolved": ["Forwarding on the path beyond the client."],
                }
            return response(request, [("respond", action)], sequence)

        [hypothesis] = view["epistemic_state"]["hypotheses"]
        if candidate is None:
            assert "verify" in payload["available_tools"] and not payload["required_stop"]
            assert (
                "NEW_COMMITTED_KNOWLEDGE" in view["investigation_progress"]["last_round"]["changes"]
            )
            candidate = hypothesis["version_ref"]
            return response(
                request,
                [
                    (
                        "verify",
                        {
                            "question": "Does the duplicate setting explain the dual-Master state?",
                            "coverage": "full_mechanism",
                            "target_hypotheses": [candidate],
                            "focus_devices": list(DEVICES),
                            "rationale": "Assess the causal gap independently.",
                        },
                    )
                ],
                sequence,
            )
        if recorded_report is None:
            feedback = payload["feedback"]
            if decision == "abstain":
                assert hva_calls == 0 and feedback["execution_outcome"] == "FAILED"
                assert feedback["reason_codes"] == ["VERIFICATION_REPORT_DISCLOSURE_UNPROVEN"]
                assert "report_ref" not in feedback
                return response(request, [("respond", {
                    "decision": "abstain", "summary": "Independent verification was unavailable.",
                })], sequence)
            assert feedback.get("status") == "PROVISIONAL" and feedback["unresolved"] == [GAP], feedback
            recorded_report = feedback["report_ref"]
            return response(
                request,
                [
                    (
                        "revise",
                        {
                            "ref": candidate,
                            "status": "PROVISIONAL",
                            "report_refs": [recorded_report],
                            "rationale": "The corroborated condition leaves the causal gap open.",
                        },
                    )
                ],
                sequence,
            )
        assert (
            hypothesis["version_ref"] != candidate
            and hypothesis["evidence_assessment"] == "PROVISIONAL"
        )
        return response(
            request,
            [
                (
                    "respond",
                    {
                        "decision": "partial",
                        "summary": "Both interfaces have the same configured real address.",
                        "hypotheses": [hypothesis["version_ref"]],
                        "reports": [recorded_report],
                        "unresolved": [GAP],
                    },
                )
            ],
            sequence,
        )

    directory = tmp_path / kind
    result = await replay(
        Namespace(
            archive=archive,
            run_dir=directory,
            model="deepseek-flash",
            capture_root=ROOT / "CTBench_question/37",
            disable_query_reuse=False,
            stop_after=7 if stable else start - 1,
            continuation_transport=continue_case,
            scoping_limits=INITIAL_SCOPING_LIMITS,
            quotas={BudgetResource(k): v for k, v in historical["termination"]["verification_budget_limits"].items()},
        )
    )
    assert seen_replanning and sha256(old_db.read_bytes()).hexdigest() == old_sha
    assert result.case_id != historical_case and result.diagnostic_decision == decision
    assert (
        result.termination["verification_budget_limits"]
        == historical["termination"]["verification_budget_limits"]
    )
    assert len(events(result, "diagnosis_replanning")) == 1
    assert len(events(result, "verification_requested")) == (1 if kind == "q1" else 0)
    if kind == "q1" and decision == "abstain":
        [failure] = events(result, "verification_model_failure")
        assert failure["actual_calls"] == 0 and not failure["dispatched"]
        assert not events(result, "verification_report_delivered")
    if kind == "q1" and decision == "partial":
        [report] = result.context_pack.prior_verification_reports
        assert (
            report["delivered"] and report["adopted_in_revise"] and not report["eligible_for_rca"]
        )
    saved = json.loads((directory / "recovered.json").read_text())
    assert saved["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")


async def test_frozen_gda_comparison_does_not_measure_changed_entrance(typed_archive_handoff, replay_scripts, tmp_path):
    """A shifted host settlement must not be compared to the frozen Q1 entrance."""
    from run_r2_closure_decisions import ARMS, run_arm

    archive, old_start, _ = history("q1")
    for arm in ARMS:
        def mock(*_):
            pytest.fail("The frozen entrance no longer matches; do not dispatch a measured call.")

        directory = tmp_path / arm
        result = await run_arm(directory, arm, archive=archive, mock=mock)
        audit = json.loads((directory / "experiment.json").read_text())
        assert audit["historical_sdk_request"] == old_start
        assert audit["measured_gda_calls"] == audit["provider_attempts"] == 0
        assert audit["stop"] == "host_settlement" and audit["verified_goals"] == []
        assert result.diagnostic_decision == "abstain" and result.termination["trigger"] == "NO_PROGRESS"
        assert not events(result, "verification_report")
        [replan] = events(result, "diagnosis_replanning")
        assert replan["invocation"] == "diagnosis:5"
