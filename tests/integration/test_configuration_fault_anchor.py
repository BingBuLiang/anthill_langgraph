"""R5b: actual native SDK, delivery, independent HVA report and SQLite response commit."""

import json
from hashlib import sha256
from pathlib import Path

from native_tool_fixture import stored_material
import pytest
from test_p3_s5_verification import events, recover, sdk_role, working_windows
from test_p3_s5_verification import s5 as s5

from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG

DEVICE = "CORE_SW_01"
PORT = "Vlanif120"
SCOPE = f"interface {PORT}"
STATE_CMD = "display vrrp verbose"
INTENT = "The stated service design requires VRRP group 1 for VLAN 120."
STATE = "VLAN 120 test: matching group 1 gateway advertisement missing; failover packets dropped.\n"
MECHANISM = (
    "VLAN 120 failover is interrupted at CORE_SW_01 because the required group 1 "
    "is not configured on Vlanif120."
)
CONFIG = (
    "#\ninterface Vlanif120\n ip address 192.0.2.2 255.255.255.0\n"
    " vrrp vrid 10 virtual-ip 192.0.2.10\n"
    "#\ninterface Vlanif121\n vrrp vrid 1 virtual-ip 198.51.100.1\n#\nreturn\n"
)
TARGET = {"match": "ENTRY_PREFIX", "tokens": ["vrrp", "vrid", "1"]}
FAILED = {
    "bad-locator-source": "CONFIGURATION_ANCHOR_WRONG_SOURCE",
    "global-family-present": "CONFIGURATION_ANCHOR_TARGET_PRESENT",
    "global-family-exact": "CONFIGURATION_ANCHOR_DESCRIPTOR_UNSUPPORTED",
    "present": "CONFIGURATION_ANCHOR_TARGET_PRESENT",
    "wrong-scope": "CONFIGURATION_ANCHOR_SCOPE_NOT_FOUND",
    "no-ending": "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
    "duplicate": "CONFIGURATION_ANCHOR_SCOPE_AMBIGUOUS",
    "filtered": "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
    "wrong-source": "CONFIGURATION_ANCHOR_WRONG_SOURCE",
    "unknown-token": "CONFIGURATION_ANCHOR_DESCRIPTOR_UNSUPPORTED",
    "other-port": "CONFIGURATION_ANCHOR_LOCATOR_MISMATCH",
    "wrong-device": "CONFIGURATION_ANCHOR_DEVICE_MISMATCH",
    "uncertain": "RCA_REPORT_NOT_SUPPORTED",
    "refuted": "RCA_CONTESTED_MECHANISM",
    "no-report": "RCA_REPORT_CITATION_REQUIRED",
    "premise-report": "RCA_REPORT_PREMISE_ONLY",
    "neighbor-scope": "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
    "unsupported": "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
    "proposed-row": "CONFIGURATION_ANCHOR_RANGE_MISMATCH",
    "unrelated-row": "CONFIGURATION_ANCHOR_RANGE_MISMATCH",
    "unknown-citation": "EVIDENCE_SPAN_NOT_FOUND",
    "scope-truncated-origin": "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
    "commit-invalidation": "REASONING_CONTEXT_CHANGED",
}


@pytest.mark.parametrize(
    "scenario",
    (
        "missing", "global-family", "global-family-present", "global-family-exact",
        "bad-locator-source",
        "no-newline",
        "unknown-syntax",
        "delayed",
        "present",
        "wrong-scope",
        "no-ending",
        "duplicate",
        "filtered",
        "wrong-source",
        "unknown-token",
        "other-port",
        "wrong-device",
        "uncertain",
        "refuted",
        "no-report",
        "scope-capture",
        "neighbor-scope",
        "unsupported",
        "proposed-row",
        "unrelated-row",
        "incorrect",
        "extraneous",
        "global-ospf",
        "global-vlan",
        "global-equivalent",
        "unknown-citation",
        "correction",
        "excerpt",
        "scope-truncated-origin",
        "folded",
        "commit-invalidation",
        "premise-report",
        "vlan-list",
    ),
)
async def test_native_configuration_anchor(s5, tmp_path, monkeypatch, scenario):
    command = CONFIG_CAPTURE
    config = CONFIG
    if scenario == "no-newline":
        config = "<core> display current-configuration\n" + CONFIG.rstrip()
    if scenario == "unknown-syntax":
        config = CONFIG.replace(" ip address", ' description "用户配置"\n ip address')
    if scenario == "delayed":
        from datetime import datetime, timedelta

        from anthill.reasoning import epistemic_recovery
        from anthill.case.orchestration import verification_runner
        from anthill.host import read_coordinator
        from anthill.host import report_authority

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=2)

        for module in (epistemic_recovery, read_coordinator, report_authority, verification_runner):
            monkeypatch.setattr(module, "datetime", Later)
    if scenario == "present":
        config = config.replace("vrid 10", "vrid 1")
    if scenario == "duplicate":
        config = config.replace("Vlanif121", PORT)
    if scenario in {"no-ending", "scope-truncated-origin"}:
        config = config.removesuffix("return\n")
    if scenario == "unsupported":
        config = config.replace("vrrp vrid 10", "description <redacted>\n vrrp vrid 10")
    if scenario == "filtered":
        command += " | include vrrp"
    if scenario in {"scope-capture", "neighbor-scope", "scope-truncated-origin"}:
        command = SCOPED_CONFIG
    if scenario == "global-equivalent":
        config = "vlan batch 100 to 140\n" + config
    if scenario == "excerpt":
        config = config.replace(
            "return\n",
            "interface GigabitEthernet1/0/0\n"
            + " description synthetic appendix text\n" * 250
            + "#\nreturn\n",
        )
    if scenario == "vlan-list":
        config = config.replace(
            " vrrp vrid 10 virtual-ip 192.0.2.10", " port trunk allow-pass vlan 100 110"
        )
    # Independent explicit probe or task design is part of this synthetic fixture,
    # never retrieved from a real device or from a benchmark's answer.
    if scenario.startswith("global-family"):
        intent = "The service requires a configured static route."
        state_text = "The static routing deployment check failed."
        if scenario == "global-family-present":
            config = "ip route-static 192.0.2.0 24 198.51.100.2\n" + config
    elif scenario == "global-ospf":
        intent = "VLAN 120 requires explicit local OSPF process 1."
        state_text = "Fault injection: OSPF process 1 absent; required adjacency unavailable.\n"
    elif scenario in {"global-vlan", "global-equivalent"}:
        intent = "Deployment controls require a standalone explicit VLAN 120 entry."
        state_text = "Deployment rejected absent standalone VLAN 120 declaration.\n"
    elif scenario == "vlan-list":
        intent = "The VLAN 120 trunk design requires a standalone explicit allowance for VLAN 120."
        state_text = "Tagged VLAN 120 test frame dropped at trunk ingress admission.\n"
    elif scenario in {"incorrect", "extraneous"}:
        intent = "The VLAN 120 interface must not have IP address 192.0.2.2."
        state_text = "VLAN 120 capture: 192.0.2.2 conflicts with primary; packets drop.\n"
    else:
        intent, state_text = INTENT, STATE
    if scenario == "uncertain":
        state_text = "No matched traffic or failover outcome was collected.\n"
    if scenario == "refuted":
        state_text = "Matched failover traffic succeeded via the independently configured peer.\n"

    mechanism = (
        MECHANISM
        if intent == INTENT
        else (f"The explicit VLAN 120 deployment requirement is violated at {DEVICE}; "
              "service is blocked.")
    )
    source_cmd = CONFIG_CAPTURE if command == SCOPED_CONFIG else command
    fixture = s5.Fixture(
        case=CTBenchCase(
            1,
            f"scenario:r5b:{scenario}",
            f"The client cannot reach 192.0.2.1 through CORE_SW_01. {intent}\n"
            "Route fault output format: fault node;destination IP;fault root cause. "
            "Fault root causes include: (1) configuration anomaly. "
            "If multiple faults exist, report each one.\n"
            "Port fault output format: fault node;fault port;fault root cause. "
            "Fault root causes include: (1) port anomaly. "
            "If multiple faults exist, report each one.",
        ),
        actions=(
            {"device": DEVICE, "command": command, "purpose": "Read original configuration."},
        ),
        replies={
            (DEVICE, cmd): json.dumps(
                {
                    "device_name": DEVICE,
                    "command_executed": cmd,
                    "status": "success",
                    "result": text,
                }
            ).encode()
            for cmd, text in ((source_cmd, config), (STATE_CMD, state_text))
        },
        catalog={DEVICE: (command, STATE_CMD)},
        candidate={
            "hypotheses": [{"mechanism": mechanism, "rationale": intent, "fault_targets": [DEVICE]}]
        },
        goal={
            "coverage": "premise" if scenario == "premise-report" else "full_mechanism",
            "purpose": "challenge",
            "focus_devices": [DEVICE],
            "question": "Was the group 1 advertisement observed?"
            if scenario == "premise-report"
            else "Does the independently sampled behavior establish the mechanism?",
            "rationale": "Check actual service behavior against the stated design.",
        },
        handoff={
            "sufficiency": "PARTIAL",
            "summary": "Original configuration collected.",
            "unresolved": ["Independent service observations required."],
        },
        label=f"R5b {scenario}",
    )
    observed = {}
    exceptions = []
    if scenario == "folded":
        from anthill.workbench import working_set

        select = working_set.select_working_set

        def exclude_from_current_view(access, feedbacks, **kwargs):
            if access.actor.startswith("diagnosis.general:") and "omit_from_wire" in observed:
                # Simulate turn-capacity pressure at the existing selection gate. Real receipts,
                # span resolver, request assembly and commit all remain on the production path.
                prior = kwargs.get("fits", lambda _: True)
                excluded = stored_material(access.store, access.case().case_id)[observed["omit_from_wire"]]
                kwargs["fits"] = lambda windows: (
                    all(row["observation_id"] != excluded for row in windows)
                    and prior(windows)
                )
            return select(access, feedbacks, **kwargs)

        monkeypatch.setattr(working_set, "select_working_set", exclude_from_current_view)
    if scenario == "commit-invalidation":
        from anthill.case.orchestration import turn_admission

        admit = turn_admission.admit_response

        def invalidate_after_gate(projector, *args, **kwargs):
            candidate, issue = admit(projector, *args, **kwargs)
            if candidate and candidate.diagnostic_decision == "complete":
                source = next(iter(candidate.anchor_bindings.values()))
                with projector.session.store.transaction() as tx:
                    tx.mark_evidence_invalid(
                        projector.session.case.case_id,
                        source.evidence_id,
                        "synthetic concurrent config invalidation",
                    )
            return candidate, issue

        monkeypatch.setattr(turn_admission, "admit_response", invalidate_after_gate)

    def checked(fn):
        def validate(*args):
            try:
                return fn(*args)
            except Exception as exc:
                exceptions.append(exc)
                raise

        return validate

    def hva(turn, payload, menu):
        if turn == 1:
            return [
                (
                    "observe",
                    {
                        "device": DEVICE,
                        "command": STATE_CMD,
                        "purpose": "Check the corresponding sampled service behavior.",
                    },
                )
            ]
        assert turn == 2 and "report" in menu
        [window] = working_windows(payload, STATE_CMD)
        assert window["text"] == state_text
        observed["state"] = window["evidence_ref"]
        status = {"uncertain": "PROVISIONAL", "refuted": "REFUTED"}.get(scenario, "SUPPORTED")
        # Negative location controls purposely allow a supported report to coexist with
        # unsuitable anchor material. The report alone cannot provide localization.
        return [
            (
                "report",
                {
                    "status": status,
                    "rationale": f"{intent} {state_text}".strip(),
                    "basis_refs": [window["evidence_ref"]],
                    "unresolved": ["Actual failure contribution has not been observed."]
                    if status == "PROVISIONAL"
                    else [],
                },
            )
        ]

    def gda(turn, payload, menu):
        assert "respond" in menu
        if turn == 3:
            available = working_windows(payload, command)
            assert available
            window = available[0]
            observed["span"] = window["evidence_ref"]
            if scenario == "excerpt":
                assert len(window["text"].encode()) < len(config.encode())
            [hyp] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            observed["hyp"] = hyp["version_ref"]
            report = payload["feedback"]
            observed["report"] = report["report_ref"]
            if scenario == "folded":
                observed["omit_from_wire"] = window["ref"]
                return [
                    (
                        "relate",
                        {
                            "relations": [
                                {
                                    "source_ref": observed["span"],
                                    "target_ref": observed["hyp"],
                                    "relation": "GROUNDS",
                                    "reason": "The capture identifies the interface.",
                                }
                            ]
                        },
                    )
                ]
        elif turn == 4 and scenario == "folded":
            assert not working_windows(payload, command)
        elif turn == 4:
            issue = payload["admission_feedback"]
            codes = {issue["code"], *(entry["code"] for entry in issue.get("errors", []))}
            assert (
                FAILED[scenario]
                if scenario != "correction"
                else "CONFIGURATION_ANCHOR_WRONG_SOURCE"
            ) in codes
            if scenario == "wrong-scope":
                assert "parent view" in issue["reason"]
            if scenario == "no-report":
                assert observed["report"] in issue["reason"]
                assert issue["errors"][0]["responsibility"] == "AGENT"
            if scenario == "bad-locator-source":
                assert ("selected[0].anchor.destination", "CTBENCH_ANSWER_FIELDS") in {
                    (row["field"], row["code"]) for row in issue["errors"]
                }
            observed["feedback"] = issue
            if scenario != "correction":
                return [
                    (
                        "respond",
                        {
                            "decision": "partial",
                            "summary": "The primary configuration "
                            "location or causal conclusion could not be established.",
                            "basis": [
                                working_windows(payload, STATE_CMD)[0]["evidence_ref"]
                                if scenario == "commit-invalidation"
                                else observed["span"]
                            ],
                            "unresolved": ["Configuration location or corroboration unverified."],
                        },
                    )
                ]
        else:
            pytest.fail(f"Unexpected GDA turn {turn}")

        anchor = {
            "kind": "CONFIGURATION",
            "fault_kind": "MISSING",
            "device": DEVICE,
            "object": SCOPE,
            "entry": None,
            "expected_spec": TARGET,
            "evidence": observed["span"],
            "fault_reason": "configuration anomaly",
            "destination": "192.0.2.1",
        }
        if scenario in {"wrong-source", "bad-locator-source"} or (scenario == "correction" and turn == 3):
            [state] = working_windows(payload, STATE_CMD)
            anchor["evidence"] = state["evidence_ref"]
            if scenario == "bad-locator-source":
                anchor["destination"] = "192.0.2.0/24"
        if scenario == "wrong-scope":
            anchor["object"] = "interface Vlanif999"
        if scenario == "neighbor-scope":
            anchor["object"] = "interface Vlanif121"
        if scenario.startswith("global-family"):
            anchor.update(object="global", expected_spec={
                "match": "EXACT_ENTRY" if scenario.endswith("exact") else "ENTRY_PREFIX",
                "tokens": ["ip", "route-static"],
            })
        if scenario == "unknown-token":
            anchor["expected_spec"] = {"match": "ENTRY_PREFIX", "tokens": ["vrrp", "vrid"]}
        if scenario == "wrong-device":
            anchor["device"] = "CORE_SW_99"
        if scenario == "other-port":
            anchor["fault_port"] = "Vlanif121"
        if scenario == "unknown-citation":
            anchor["evidence"] = "span:never-delivered"
        if scenario in {"global-ospf", "global-vlan", "global-equivalent"}:
            tokens = ["ospf", "1"] if scenario == "global-ospf" else ["vlan", "120"]
            anchor.update(object="global", expected_spec={"match": "EXACT_ENTRY", "tokens": tokens})
        if scenario == "vlan-list":
            anchor["expected_spec"] = {
                "match": "EXACT_ENTRY",
                "tokens": ["port", "trunk", "allow-pass", "vlan", "120"],
            }
        if scenario in {"incorrect", "extraneous", "proposed-row", "unrelated-row"}:
            entry = "ip address 192.0.2.2 255.255.255.0"
            if scenario == "proposed-row":
                entry = "No vrrp vrid 1"
            if scenario == "unrelated-row":
                entry = "vrrp vrid 1 virtual-ip 198.51.100.1"
            anchor.update(
                fault_kind="EXTRANEOUS" if scenario == "extraneous" else "INCORRECT",
                entry=entry,
                expected_spec=None,
            )
        return [
            (
                "respond",
                {
                    "decision": "complete",
                    "summary": mechanism,
                    "selected": [
                        {
                            "hypothesis": observed["hyp"],
                            "reports": [] if scenario == "no-report" else [observed["report"]],
                            "anchor": anchor,
                        }
                    ],
                    "basis": [observed["span"]],
                    "explained_symptoms": [mechanism],
                },
            )
        ]

    directory = tmp_path / scenario
    result, store = await s5.run(
        fixture,
        directory,
        calls=4,
        live=False,
        offline_hva=checked(hva),
        offline_gda=checked(gda),
    )
    if exceptions:
        raise exceptions[0]
    [report] = events(result, "verification_report")
    [delivery] = events(result, "verification_report_delivered")
    assert report["report_ref"] == delivery["report_ref"] == observed["report"]
    assert not report.get("claims")
    assert (
        len(
            [
                event
                for event in events(result, "diagnosis_turn")
                if event.get("diagnostic_decision")
            ]
        )
        == 1
    )
    assert result.termination["verification_budget_used"]["NETWORK_READ"] == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
        committed = tx.get(result.case_id).diagnosis_result
        assert committed == result.diagnosis_result
    if scenario in FAILED:
        assert observed["feedback"]["committed"] is False
        assert result.diagnostic_decision == "partial"
        assert not committed.anchor_bindings
        return

    assert result.diagnostic_decision == "complete"
    [anchor] = committed.proposal.anchors
    [binding] = committed.anchor_bindings.values()
    assert binding.span.span_id == stored_material(store, result.case_id)[observed["span"]]
    assert binding.citation_receipt_ids
    assert not binding.claims
    if scenario in {"incorrect", "extraneous"}:
        assert binding.anchor_entry == "ip address 192.0.2.2 255.255.255.0"
        assert binding.fault_kind == scenario.upper()
        assert not binding.scope_range
    else:
        assert anchor.fault_kind == binding.fault_kind == "MISSING"
        assert anchor.expected_spec == binding.expected_spec
        assert binding.anchor_entry is None
        assert binding.scope_range is not None
        start, end = binding.scope_range
        if scenario == "excerpt":
            assert len(binding.citation_receipt_ids) >= 2
        else:
            assert binding.span.start_byte <= start < end <= binding.span.end_byte
        assert "Explicit " in anchor.localization
        assert binding.anchor_object == ("global" if scenario.startswith("global") else SCOPE)
        assert not committed.configuration_sources
        with store.transaction(write=False) as tx:
            archived = tx.get(result.case_id)
        raw = store.read_raw_output(
            archived, binding.observation_id, "stdout", byte_range=binding.scope_range
        )
        if scenario.startswith("global") or scenario == "unknown-syntax":
            assert raw.data == config.encode()
        else:
            assert raw.data.startswith(SCOPE.encode())
            assert b"Vlanif121" not in raw.data
        assert "write" not in anchor.model_dump() and "repair" not in anchor.model_dump()
        rebuilt = await recover(s5, fixture, result, store)
        assert rebuilt["diagnosis_result"] == committed.model_dump(mode="json")
        assert rebuilt["historical_rendered_answer"] == result.rendered_answer
        if scenario == "delayed":
            [audit] = rebuilt["current_epistemic"]["verification_reports"]
            assert audit["eligible_for_rca"] and audit["delivered"]
            from anthill.case.application import VerificationCaseApplication
            from anthill.contracts.context_pack import ContextEpochs
            from anthill.ctbench.session import CTBenchEnvironment
            from anthill.network.capabilities import CapabilityRegistry

            app = VerificationCaseApplication(
                environment=CTBenchEnvironment(s5.StaticReplay(fixture.replies)),
                domain_store=store, capabilities=CapabilityRegistry(()), allow_model_raw_output=True,
            )
            other = await app.recover_diagnosis(
                result.case_id, current_epochs=ContextEpochs(config_epoch="new", state_epoch="new"),
            )
            [stale] = other["current_epistemic"]["verification_reports"]
            assert stale["delivered"] and not stale["eligible_for_rca"]
    if scenario == "correction":
        decisions = []
        for path in sorted((directory / "sdk").glob("*-response.json")):
            body = json.loads(path.read_bytes())["body"]
            for call in body["choices"][0]["message"].get("tool_calls", []):
                if call["function"]["name"] == "respond":
                    decisions.append((call["id"], json.loads(call["function"]["arguments"])))
        assert len(decisions) == 2 and decisions[0][0] != decisions[1][0]
        before, after = [row["selected"][0]["anchor"] for _, row in decisions]
        assert before["evidence"] != after["evidence"]
        assert before | {"evidence": after["evidence"]} == after
        assert any(
            "WRONG_SOURCE" in row.get("content", "")
            for wire, _ in sdk_role(directory, "# General Diagnosis Agent")
            for row in wire["messages"]
            if row["role"] == "tool"
        )


def test_original_q37_anchor_calls_remain_immutable():
    archive = Path(".anthill/ctbench/20261210-123608-Q37/sdk")
    if not archive.is_dir():
        pytest.skip("Private Q37 SDK evidence is not present")
    from pydantic import ValidationError

    from anthill.contracts.diagnosis import ResponseAnchor

    for sequence in range(21, 27):
        path = archive / f"{sequence:04d}-response.json"
        raw = path.read_bytes()
        digest = sha256(raw).digest()
        body = json.loads(raw)["body"]
        [call] = body["choices"][0]["message"]["tool_calls"]
        [selected] = json.loads(call["function"]["arguments"])["selected"]
        old = selected["anchor"]
        assert old.get("kind", "CONFIGURATION") == "CONFIGURATION"
        with pytest.raises(ValidationError, match="configuration_anchor_fields"):
            ResponseAnchor.model_validate(old)
        assert sha256(path.read_bytes()).digest() == digest
