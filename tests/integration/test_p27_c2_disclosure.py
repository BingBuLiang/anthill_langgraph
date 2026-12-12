"""Actual-wire C2 disclosure checkpoints, with synthetic sources only."""

import json
import socket
from datetime import UTC, datetime

from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime
from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.orchestration.verification_runner import VerificationRunner
from anthill.case.orchestration.report_admission import committed_report
from anthill.case.orchestration.session import DiagnosisSession
from anthill.contracts.communication import AgentEndpoint
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
from test_r1_multihop_integration import _environment, COMMAND

MARKER = "SYNTHETIC-UNREFERENCED-DISCLOSURE-487"


@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("scenario", ["same", "denied", "folded", "revoked"])
async def test_hva_disclosure_uses_acknowledged_inputs_not_basis(tmp_path, monkeypatch, scenario):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("No external DNS"))
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: _environment({
        "CE": "C" * 90 + "\n", "ISP": MARKER + " " + "I" * 55 + "\n",
    }))
    if scenario == "folded":
        monkeypatch.setitem(ROLE_RAW_TURN_BYTES, "verifier", 100)
    original = DiagnosisSession.permits_relation_source
    execute = VerificationRunner.execute_verification
    settings = {"hva": 0, "gda": 0}
    seen = {}

    def deny_receiver(self, row):
        return not (
            scenario in {"denied", "folded"} and "origin" in seen
            and row.observation_id == stored_material(self.store, self.case.case_id)[seen["origin"]]
        ) and original(self, row)

    async def execute_then_revoke(self, action):
        report = await execute(self, action)
        if scenario == "revoked":
            assert report.report_ref
            with self.session.store.transaction() as tx:
                tx.append_invalidation(report.case_id, EvidenceInvalidation(
                    evidence_id=f"ev:{stored_material(self.session.store, report.case_id)[seen['origin']]}:raw-cli", kind=InvalidationKind.RELIABILITY,
                    reason="Synthetic source revocation before recipient projection.",
                    recorded_at=datetime.now(UTC),
                ))
            self.session.refresh_projection_evidence()
        return report

    monkeypatch.setattr(DiagnosisSession, "permits_relation_source", deny_receiver)
    monkeypatch.setattr(VerificationRunner, "execute_verification", execute_then_revoke)

    def observe(device):
        return runtime.tools_reply("observe", {"device": device, "command": COMMAND,
                                              "purpose": "Check available local state."})

    def provider(req):
        assert req.url.host == "fixture.invalid"
        wire = json.loads(req.content)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        p = json.loads(wire["messages"][-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            settings["hva"] += 1
            windows = material_ranges(p)
            if settings["hva"] == 1:
                return observe("ISP")
            if settings["hva"] == 2:
                [source] = [row for row in windows if MARKER in (row.get("text") or "")]
                seen["origin"] = source["ref"]
                if scenario == "folded":
                    return observe("CE")
            else:
                assert settings["hva"] == 3 and scenario == "folded"
                assert not any(MARKER in (row.get("text") or "") for row in windows)
                assert windows
            return runtime.tools_reply("report", {
                "status": "UNDETERMINED", "rationale": MARKER,
                "limitations": [MARKER], "basis_refs": [],
            })
        settings["gda"] += 1
        if settings["gda"] == 1:
            return runtime.tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "A local attachment may contribute.",
                "rationale": "Consider an alternative before attributing this incident.",
                "fault_targets": ["CE"],
            }]})
        if settings["gda"] == 2:
            [row] = p["context_pack"]["epistemic_state"]["hypotheses"]
            return runtime.tools_reply("verify", {
                "question": "Is the reported issue local?",
                "rationale": "Look for independently relevant evidence.",
                "target_hypotheses": [row["version_ref"]], "focus_devices": ["CE"],
            })
        seen["wire"] = wire
        (tmp_path / "recipient-wire.json").write_bytes(bytes(req.content))
        seen["feedback"] = p["feedback"]
        return runtime.tools_reply("abstain", {"reason": "The premise is not established."})

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"}, devices=("CE", "ISP"),
    )
    assert settings["hva"] == (3 if scenario == "folded" else 2), result.termination
    assert "wire" in seen, result.termination
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        [commit] = [row for row in journal if row["kind"] == "verification_report"]
        pin = commit["payload"]
        assert MARKER not in json.dumps(commit)
        assert "rationale" not in pin and "basis_refs" not in pin
        actual = commit["epistemic_commit"]["communication_sources"]
        assert stored_material(store, result.case_id)[seen["origin"]] in {row[0] for row in actual["observations"]}
        saved = committed_report(tx, result.case_id, pin)
        assert saved.rationale == MARKER and saved.limitations == (MARKER,)
        assert saved.basis_refs == ()
        envelope = tx.communication(result.case_id, pin["communication_ref"], receiver=AgentEndpoint(
            role="diagnosis.general", execution_ref=pin["receiver_ref"],
        ))
        assert envelope is not None and envelope.correlation_ref in actual["communications"]
    if scenario == "same":
        assert seen["feedback"]["limitations"] == [MARKER]
        assert len(runtime.events(result, "verification_report_delivered")) == 1
    else:
        assert MARKER not in json.dumps(seen["wire"])
        assert seen["feedback"]["stop_reason"] == "VERIFICATION_REPORT_DISCLOSURE_UNPROVEN"
        assert "report_ref" not in seen["feedback"]
        assert not runtime.events(result, "verification_report_delivered")
