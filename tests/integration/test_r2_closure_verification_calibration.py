"""Drive production REPORT admission with materially different verification inputs."""

from native_tool_fixture import stored_material
import pytest
from test_p3_s5_verification import (
    claim,
    claim_rows,
    events,
    recover,
    sdk_role,
    working_windows,
)
from test_p3_s5_verification import s5 as s5


@pytest.mark.parametrize(
    ("scenario", "coverage", "status"),
    [
        ("v1", "full_mechanism", "SUPPORTED"),
        ("v2", "full_mechanism", "PROVISIONAL"),
        ("v2", "full_mechanism", "UNDETERMINED"),
        ("v2", "premise", "SUPPORTED"),
        ("v3", "full_mechanism", "REFUTED"),
    ],
)
async def test_hva_calibrates_report_on_distinct_delivered_material(
    s5,
    tmp_path,
    scenario,
    coverage,
    status,
):
    from run_r2_closure_verification import CONFIG, ENTRY, INTERFACE, NEIGHBORS, calibration_fixture

    fixture = calibration_fixture(scenario, coverage=coverage)
    directory = tmp_path / "calibration"
    statement = "The capture contains the stated OSPF configuration for this investigation."
    gap = "The process 20 stanza cannot establish the process 10 neighbor's active configuration."
    rationale = None
    evidence = {}
    configuration = None
    report_ref = None
    decision_rejected = False
    reviewed_refutation = False
    errors = []

    def checked(provider):
        def invoke(*args):
            try:
                return provider(*args)
            except Exception as exc:
                errors.append(exc)
                raise

        return invoke

    def hva(turn, payload, menu):
        nonlocal rationale
        if turn in {1, 2}:
            command = CONFIG if turn == 1 else NEIGHBORS
            if turn == 2:
                [window] = working_windows(payload, CONFIG)
                evidence[CONFIG] = window["evidence_ref"], window["text"]
            [capture] = [
                row
                for row in payload["context"]["materials"]
                if row["command"] == command
            ]
            return [
                (
                    "look",
                    {
                        "request": {
                            "operation": "restore",
                            "stream": "stdout",
                            "observation_ids": [capture["ref"]],
                        }
                    },
                )
            ]
        if turn == 3:
            [window] = working_windows(payload, NEIGHBORS)
            evidence[NEIGHBORS] = window["evidence_ref"], window["text"]
            return [
                (
                    "observe",
                    {
                        "device": s5.DEVICE,
                        "command": INTERFACE,
                        "purpose": "Check the active process and interface behavior for the peer.",
                    },
                )
            ]
        if turn == 4:
            [window] = working_windows(payload, INTERFACE)
            evidence[INTERFACE] = window["evidence_ref"], window["text"]
            config, neighbors, operational = (
                evidence[cmd][1] for cmd in (CONFIG, NEIGHBORS, INTERFACE)
            )
            if "No Hellos (Passive interface)" in operational:
                assert (
                    ENTRY in config
                    and "0 neighbors" in neighbors
                    and "one Full neighbor" in operational
                )
                rationale = (
                    "Matching process, passive configuration and local interface state explain the "
                    "missing adjacency. A Full neighbor elsewhere argues against a process-wide "
                    "failure. No packet timestamp is available."
                )
            elif "Hello due" in operational:
                assert "no passive-interface Ethernet1" in config and "INIT" in neighbors
                rationale = (
                    "The effective exception and active Hello timer contradict passive suppression."
                )
            else:
                assert (
                    "router ospf 20" in config
                    and "OSPF 10" in neighbors
                    and "unavailable" in operational
                )
                rationale = (
                    "The configuration explicitly includes the passive statement in process 20."
                    if coverage == "premise"
                    else f"The observed stanza is a candidate condition. {gap}"
                )
            return [
                (
                    "claim",
                    {
                        "claims": [
                            claim(
                                statement,
                                basis=[evidence[CONFIG][0]],
                                verdict="SUPPORTED",
                                rationale="The running configuration states the literal settings.",
                            )
                        ]
                    },
                )
            ]
        [assessment] = claim_rows(payload).values()
        assert assessment["evaluations"][0]["basis"][0]["ref"] == evidence[CONFIG][0]
        assert turn == 5 and "report" in menu
        return [
            (
                "report",
                {
                    "status": status,
                    "rationale": rationale,
                    "basis_refs": [
                        assessment["version_ref"],
                        evidence[NEIGHBORS][0],
                        evidence[INTERFACE][0],
                    ],
                    "unresolved": [gap] if scenario == "v2" and coverage != "premise" else [],
                },
            )
        ]

    def gda(turn, payload, menu):
        nonlocal configuration, report_ref, decision_rejected, reviewed_refutation
        [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
        ref = hypothesis["version_ref"]
        if turn == 3:
            assert "respond" in menu and payload["feedback"]["status"] == status
            report_ref = payload["feedback"]["report_ref"]
            [window] = working_windows(payload, CONFIG)
            configuration = window["evidence_ref"]
            complete = {
                "decision": "complete",
                "summary": "Passive OSPF configuration prevents adjacency.",
                "selected": [
                    {
                        "hypothesis": ref,
                        "reports": [report_ref],
                        "anchor": {
                            "device": s5.DEVICE,
                            "object": "router ospf 10",
                            "fault_kind": "INCORRECT",
                            "entry": ENTRY.strip(),
                            "evidence": configuration,
                            "fault_port": "Ethernet1",
                            "fault_reason": "interface protocol parameter error",
                        },
                    }
                ],
                "basis": [configuration],
                "explained_symptoms": [
                    "The passive setting suppresses Hellos on the affected interface."
                ],
            }
            return [("respond", complete)]
        if turn == 4:
            feedback = payload["admission_feedback"]
            codes = {feedback["code"], *(row["code"] for row in feedback.get("errors", []))}
            assert (
                "RCA_CONTESTED_MECHANISM"
                if scenario == "v3"
                else "RCA_REPORT_PREMISE_ONLY" if coverage == "premise" else "RCA_REPORT_NOT_SUPPORTED"
            ) in codes
            decision_rejected = True
            if scenario == "v3":
                return [
                    (
                        "revise",
                        {
                            "ref": ref,
                            "status": "REFUTED",
                            "report_refs": [report_ref],
                            "rationale": rationale,
                        },
                    )
                ]
        if scenario == "v3":
            assert hypothesis["evidence_assessment"] == "REFUTED"
            reviewed_refutation = True
        return [
            (
                "respond",
                {
                    "decision": "partial",
                    "summary": "The local OSPF configuration is established.",
                    "basis": [configuration],
                    "unresolved": ["The precise cause for the peer still needs investigation."],
                },
            )
        ]

    result, store = await s5.run(
        fixture, directory, calls=5, offline_hva=checked(hva), offline_gda=checked(gda)
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == ("complete" if scenario == "v1" else "partial")
    assert decision_rejected == (scenario != "v1") and reviewed_refutation == (scenario == "v3")
    [report] = events(result, "verification_report")
    assert report["conclusion"] == status and report["execution_outcome"] == "COMPLETED"
    assert report["coverage"] == (
        "FULL_MECHANISM" if coverage == "full_mechanism" else "PREMISE_ONLY"
    )
    assert len(report["claims"]) == 1
    index = stored_material(store, result.case_id)
    assert {pin["ref"] for pin in report["material"]} == {index[ref] for ref, _ in evidence.values()}
    [assignment] = events(result, "verification_assignment")
    assert all(
        any(
            row["actor"] == assignment["assignment_ref"] and row["evidence_ref"] == index[ref]
            for row in events(result, "evidence_window_delivered")
        )
        for ref, _ in evidence.values()
    )
    [received] = result.context_pack.prior_verification_reports
    assert received["delivered"] and received["eligible_for_rca"] == (scenario == "v1")
    if scenario == "v2" and coverage == "full_mechanism":
        assert report["unresolved_conditions"] == [gap]
    if scenario == "v1":
        assert "No packet timestamp" in report["rationale"] and not report.get(
            "unresolved_conditions"
        )
    wire, _ = next(sdk_role(directory, "# Hypothesis Verification Agent"))
    prompt = wire["messages"][0]["content"]
    assert "without direct measurement of every event" in prompt
    assert "An unavailable observation adds no support or refutation by itself." in prompt
    assert "A premise assessment applies to that premise." in prompt
    report_tool = next(
        row["function"] for row in wire["tools"] if row["function"]["name"] == "report"
    )
    assert "when the material supports a judgment" in report_tool["description"]
    reopened = await recover(s5, fixture, result, store)
    assert reopened["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
