"""R5b closure: hostile references and changed authority through native respond."""

import json
from datetime import UTC, datetime

from native_tool_fixture import stored_material
import pytest
from test_configuration_fault_anchor import (
    CONFIG,
    DEVICE,
    INTENT,
    MECHANISM,
    SCOPE,
    STATE,
    STATE_CMD,
    TARGET,
)
from test_p3_s5_verification import events, sdk_role, working_windows
from test_p3_s5_verification import s5 as s5

from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CONFIG_CAPTURE
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind

OTHER = "CORE_SW_02"
ALT = "interface Vlanif122"
QUESTION = (
    f"The client cannot reach 192.0.2.1 through {DEVICE}. {INTENT}\n"
    "Route fault output format: fault node;destination IP;fault root cause. "
    "Fault root causes include: (1) configuration anomaly. "
    "If multiple faults exist, report each one.\n"
    "Port fault output format: fault node;fault port;fault root cause. "
    "Fault root causes include: (1) port anomaly. If multiple faults exist, report each one."
)
EXPECTED = {
    "foreign-evidence": ("EVIDENCE_NOT_FOUND", "evidence"),
    "foreign-span": ("EVIDENCE_SPAN_NOT_FOUND", "evidence"),
    "foreign-receipt": ("DIAGNOSIS_BASIS_WRONG_TYPE", "evidence"),
    "local-receipt": ("DIAGNOSIS_BASIS_WRONG_TYPE", "evidence"),
    "policy-denial": ("EVIDENCE_SPAN_OUTSIDE_SCOPE", "evidence"),
    "invalidated": ("EVIDENCE_SPAN_OUTSIDE_SCOPE", "evidence"),
    "superseded": ("EVIDENCE_SPAN_STALE", "evidence"),
    "epoch": ("EVIDENCE_SPAN_STALE", "evidence"),
    "task-exclusion": ("EXCLUDED_FAULT_TARGET", "device"),
    "hypothesis-target": ("RCA_ANCHOR_OUTSIDE_MECHANISM_FAULT_TARGETS", "device"),
    "structured-interface": ("CONFIGURATION_ANCHOR_LOCATOR_MISMATCH", "fault_port"),
}
TRANSITION = {"policy-denial", "invalidated", "superseded", "epoch"}


def fixture(s5, scenario):
    other = scenario in {"task-exclusion", "hypothesis-target"}
    config = CONFIG.replace("interface Vlanif121", ALT).replace("vrid 1 virtual", "vrid 2 virtual")
    captures = {(DEVICE, CONFIG_CAPTURE): config, (DEVICE, STATE_CMD): STATE}
    if other:
        captures[(OTHER, CONFIG_CAPTURE)] = config
    return s5.Fixture(
        case=CTBenchCase(
            1,
            f"scenario:r5b-closure:{scenario}",
            QUESTION,
            (OTHER,) if scenario == "task-exclusion" else (),
        ),
        actions=tuple(
            {
                "device": node,
                "command": CONFIG_CAPTURE,
                "purpose": "Compare original configuration.",
            }
            for node in (DEVICE, OTHER)
            if (node, CONFIG_CAPTURE) in captures
        ),
        replies={
            (node, command): json.dumps(
                {
                    "status": "success",
                    "device_name": node,
                    "command_executed": command,
                    "result": text,
                }
            ).encode()
            for (node, command), text in captures.items()
        },
        catalog={
            node: tuple(cmd for dev, cmd in captures if node == dev)
            for node in {node for node, _ in captures}
        },
        candidate={
            "hypotheses": [
                {"mechanism": MECHANISM, "rationale": INTENT, "fault_targets": [DEVICE]},
            ]
        },
        goal={
            "coverage": "full_mechanism",
            "purpose": "challenge",
            "focus_devices": [DEVICE],
            "question": "Did the observed service interruption have this mechanism?",
            "rationale": "Use independent sampled behavior.",
        },
        handoff={
            "sufficiency": "PARTIAL",
            "summary": "Collected explicit configuration.",
            "unresolved": ["Independent service observations required."],
        },
        label=f"R5b closure {scenario}",
    )


def complete(payload, ref, *, device=DEVICE, scope=SCOPE, port=None, basis=None):
    [hyp] = payload["context_pack"]["epistemic_state"]["hypotheses"]
    return [
        (
            "respond",
            {
                "decision": "complete",
                "summary": MECHANISM,
                "selected": [
                    {
                        "hypothesis": hyp["version_ref"],
                        "reports": [payload["feedback"]["report_ref"]],
                        "anchor": {
                            "kind": "CONFIGURATION",
                            "fault_kind": "MISSING",
                            "object": scope,
                            "entry": None,
                            "expected_spec": TARGET,
                            "device": device,
                            "evidence": ref,
                            "fault_port": port,
                            "destination": "192.0.2.1",
                            "fault_reason": "configuration anomaly",
                        },
                    }
                ],
                "basis": [basis or working_windows(payload, STATE_CMD)[0]["evidence_ref"]],
                "explained_symptoms": [MECHANISM],
            },
        )
    ]


def witness(turn, payload, menu):
    if turn == 1:
        return [
            (
                "observe",
                {"device": DEVICE, "command": STATE_CMD, "purpose": "Check sampled behavior."},
            )
        ]
    assert turn == 2 and "report" in menu
    [state] = working_windows(payload, STATE_CMD)
    assert state["text"] == STATE
    return [
        (
            "report",
            {
                "status": "SUPPORTED",
                "rationale": f"{INTENT} {STATE}".strip(),
                "basis_refs": [state["evidence_ref"]],
            },
        )
    ]


def authority_snapshot(session):
    with session.store.transaction(write=False) as tx:
        case_id = session.case.case_id
        persisted = tx.get(case_id)
        _, ledger = tx.budget(case_id, "VERIFICATION")
        journal = tx.diagnosis_events(case_id)
        return {
            "decision": persisted.diagnosis_result,
            "observations": tuple(o.observation_id for o in tx.observations(case_id)),
            "evidence": tuple(e.evidence_id for e in tx.evidence(case_id, include_invalid=True)),
            "retained_spans": tuple(s.span_id for s in tx.spans(case_id)),
            "receipts": tuple(
                row["payload"]["receipt_id"]
                for row in journal
                if row["kind"] == "evidence_window_delivered"
            ),
            "confirmed_access_receipts": tuple(sorted(session.access.receipts)),
            "read_budget": ledger.used.get(BudgetResource.NETWORK_READ, 0),
            "access_budget": ledger.used.get(BudgetResource.EVIDENCE_ACCESS, 0),
            "raw_budget": ledger.used.get(BudgetResource.MODEL_RAW_BYTES, 0),
            "scope": tx.scope(case_id).model_dump(mode="json"),
        }


@pytest.mark.parametrize("scenario", (*EXPECTED, "text-only-mismatch"))
async def test_missing_anchor_current_authority(s5, tmp_path, monkeypatch, scenario):
    foreign = None
    if scenario.startswith("foreign-"):

        def donor_gda(turn, payload, _):
            assert turn == 3
            [window] = working_windows(payload, CONFIG_CAPTURE)
            return complete(payload, window["evidence_ref"])

        donor, donor_store = await s5.run(
            fixture(s5, "donor"),
            tmp_path / "donor",
            live=False,
            offline_gda=donor_gda,
            offline_hva=witness,
        )
        [binding] = donor.diagnosis_result.anchor_bindings.values()
        assert binding.fault_kind == "MISSING" and binding.span and binding.citation_receipt_ids
        foreign = {
            "foreign-evidence": binding.evidence_id,
            "foreign-span": binding.span.span_id,
            "foreign-receipt": f"receipt:{binding.citation_receipt_ids[0]}",
        }[scenario]

    seen = {}
    errors = []
    original_pack = DiagnosisContextProjector.pack
    original_review = TurnAdmissionService.review_native_decision

    def next_pack(projector, *args, **kwargs):
        if seen.pop("transition", False):
            session = projector.session
            index = stored_material(session.store, session.case.case_id)
            source = next(
                o for o in session.committed_observations if o.observation_id == index[seen["observation"]]
            )
            if scenario == "epoch":
                # Move the current runtime configuration epoch; never change the captured row
                # or rewrite the issued receipt. Assembly and both reference gates are real.
                fresh = session.epochs.model_copy(update={"config_epoch": "r5b:advanced"})
                session.epochs = session.access.epochs = fresh
            elif scenario == "policy-denial":
                # Change only the real probe Gateway's current catalog, not its validator.
                gateway = session.validate_read_request.__self__
                catalog = gateway._cli_policy.command_catalog
                gateway._cli_policy = type(gateway._cli_policy)(
                    {**catalog, DEVICE: (STATE_CMD,)},
                    1,
                )
                assert not session.permits_relation_source(source)
            else:
                with session.store.transaction() as tx:
                    if scenario == "invalidated":
                        tx.append_invalidation(
                            session.case.case_id,
                            EvidenceInvalidation(
                                evidence_id=f"ev:{source.observation_id}:raw-cli",
                                reason="R5b revoke unreliable archived config",
                                kind=InvalidationKind.RELIABILITY,
                                recorded_at=datetime.now(UTC),
                            ),
                        )
                    else:
                        tx.append_invalidation(
                            session.case.case_id,
                            EvidenceInvalidation(
                                evidence_id=f"ev:{source.observation_id}:raw-cli",
                                reason="R5b newer capture supersedes original",
                                kind=InvalidationKind.SUPERSEDED,
                                recorded_at=datetime.now(UTC),
                            ),
                        )
                session.refresh_projection_evidence()
            seen["transitioned"] = True
        return original_pack(projector, *args, **kwargs)

    def observe_review(service, action, revision, stop, identity):
        if getattr(action, "selected", None):
            session = service.session
            before = authority_snapshot(session)
            rejected = original_review(service, action, revision, stop, identity)
            after = authority_snapshot(session)
            if scenario != "text-only-mismatch":
                assert rejected is not None and rejected.get("committed") is False
                assert before == after and after["decision"] is None
            seen["transaction"] = (identity, before, after)
            return rejected
        return original_review(service, action, revision, stop, identity)

    def gda(turn, payload, menu):
        try:
            assert "respond" in menu
            if turn == 3:
                ref_device = (
                    OTHER if scenario in {"task-exclusion", "hypothesis-target"} else DEVICE
                )
                [window] = [
                    w for w in working_windows(payload, CONFIG_CAPTURE) if w["device"] == ref_device
                ]
                seen.update(
                    observation=window["ref"],
                    span=window["evidence_ref"],
                    evidence=next(row["evidence_id"] for row in payload["context_pack"]["materials"] if row["ref"] == window["ref"]),
                    receipt=window["source_ref"],
                )
                seen["saved_report"] = payload["feedback"]
                seen["saved_basis"] = working_windows(payload, STATE_CMD)[0]["evidence_ref"]
                if scenario in TRANSITION:
                    seen["transition"] = True
                    return [
                        (
                            "look",
                            {"request": {"operation": "query_topology", "mode": "LIST_DEVICES"}},
                        )
                    ]
                return complete(
                    payload,
                    foreign
                    or (
                        seen["receipt"]
                        if scenario == "local-receipt"
                        else seen["span"]
                    ),
                    device=ref_device,
                    scope=ALT
                    if scenario in {"structured-interface", "text-only-mismatch"}
                    else SCOPE,
                    port="Vlanif120" if scenario == "structured-interface" else None,
                )
            if turn == 4 and scenario in TRANSITION:
                assert seen["transitioned"]
                windows = working_windows(payload, CONFIG_CAPTURE)
                if scenario in {"policy-denial", "invalidated"}:
                    assert not windows
                seen["projection_after_transition"] = [
                    {key: row.get(key) for key in ("evidence_ref", "source_ref", "epoch_match")}
                    for row in windows
                ]
                return complete(
                    payload | {"feedback": seen["saved_report"]},
                    seen["span"],
                    basis=seen["saved_basis"],
                )
            assert turn == (5 if scenario in TRANSITION else 4)
            issue = payload["admission_feedback"]
            error_code, field = EXPECTED[scenario]
            assert any(
                (row["code"], row["field"]) == (error_code, f"selected[0].anchor.{field}")
                for row in issue.get("errors", ())
            ), issue
            seen["issue"] = issue
            return [
                (
                    "respond",
                    {"decision": "abstain", "summary": "Anchor rejected under current authority."},
                )
            ]
        except Exception as exc:
            errors.append(exc)
            raise

    monkeypatch.setattr(DiagnosisContextProjector, "pack", next_pack)
    monkeypatch.setattr(TurnAdmissionService, "review_native_decision", observe_review)
    out = tmp_path / "recipient"
    result, store = await s5.run(
        fixture(s5, scenario),
        out,
        live=False,
        offline_gda=gda,
        offline_hva=witness,
    )
    if errors:
        raise errors[0]
    identity, before, after = seen["transaction"]
    assert before["decision"] is None
    with store.transaction(write=False) as tx:
        final = tx.get(result.case_id).diagnosis_result
        assert final == result.diagnosis_result
    if foreign is not None:
        assert donor.case_id != result.case_id and donor_store.path != store.path
        assert all(
            foreign not in json.dumps(wire)
            for wire, _ in list(sdk_role(out, "# General Diagnosis Agent"))[:3]
        )
    if scenario == "text-only-mismatch":
        assert result.diagnostic_decision == "complete"
        [binding] = final.anchor_bindings.values()
        assert binding.anchor_object == ALT and binding.anchor_entry is None
        assert "Vlanif120" in next(iter(final.mechanisms.values()))
        assert binding.subject_key and binding.observation_id == stored_material(store, result.case_id)[seen["observation"]]
    else:
        assert result.diagnostic_decision == "abstain"
        assert not final.anchor_bindings and not final.proposal.anchors
        assert all(
            e.get("diagnostic_decision") != "complete" for e in events(result, "diagnosis_turn")
        )
        assert before == after
        assert (
            result.termination["verification_budget_used"]["NETWORK_READ"] == before["read_budget"]
        )
    (out / "authority.json").write_text(
        json.dumps(
            {
                "scenario": scenario,
                "case_id": result.case_id,
                "invocation": identity,
                "donor_case": donor.case_id if foreign else None,
                "submitted_foreign_ref": foreign,
                "current_source": {
                    key: seen[key] for key in ("observation", "span", "evidence", "receipt")
                },
                "before": before,
                "after": after if scenario != "text-only-mismatch" else None,
                "issue": seen.get("issue"),
                "projection_after_transition": seen.get("projection_after_transition"),
            },
            indent=2,
        )
    )
