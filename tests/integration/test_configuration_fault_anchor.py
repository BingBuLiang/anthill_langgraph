"""Raw configuration anchor provenance through the Case, SQLite and mock SDK wire."""

import json
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_runtime_evaluation as runtime

from anthill.case.records import CaseStatus
from anthill.evidence.status import EvidenceOrigin
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.host.history import delivered_messages
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

EPOCH = "fixture:config"
OBS = "fixture-config"
RAW = f"ev:{OBS}:raw-cli"
CONFIG = b"vlan 10\ninterface EXAMPLE1\n description archive-label\n!\nend\n"


def captured_config(store, data, *, command="show running-config", complete=True, metadata=None):
    case = runtime.CASE
    now = datetime.now(UTC)
    digest = store.raw_outputs(case).put(data)
    source = RawOutputRef(
        stream="stdout",
        digest=digest,
        captured_bytes=len(data),
        capture_complete=complete,
        truncated=complete is False,
    )
    request = ReadRequest(
        case_id=case,
        request_id="gather",
        device="EXAMPLE",
        operation="READ_CLI",
        args={"command": command},
    )
    with store.transaction() as tx:
        tx.append_observation(
            ObservationRecord(
                case_id=case,
                observation_id=OBS,
                request_id=request.request_id,
                device="EXAMPLE",
                operation=request.operation,
                request=request,
                status="SUCCEEDED",
                collected_at=now,
                raw_archive_status="AVAILABLE",
                raw_output_refs=(source,),
                payload={
                    "source": "CTBENCH_STATIC_REPLAY",
                    "executed_command": command,
                    "config_epoch": EPOCH,
                    **(metadata or {}),
                },
                truncated=complete is False,
            )
        )
        tx.append_evidence(
            EvidenceRecord(
                case_id=case,
                observation_id=OBS,
                evidence_id=RAW,
                subject_key="config/capture",
                origin=EvidenceOrigin.EXPLICIT_CONFIG,
                fact={"kind": "raw_cli"},
                coverage=Coverage(
                    domain="fixture/archive", completeness="COMPLETE", negative_proof="OPEN_WORLD"
                ),
                version=VersionAnchor(config_epoch=EPOCH, observed_at=now),
                parser_version="fixture",
            )
        )


async def runtime_anchor(
    store,
    monkeypatch,
    *,
    data=CONFIG,
    command="show running-config",
    complete=True,
    metadata=None,
    alter=None,
    windows=None,
    precheck_error=None,
    transition=None,
    correct=None,
    claim_coverage=None,
    two_locations=False,
):
    app_class = runtime.VerificationCaseApplication

    def app(**kwargs):
        kwargs["environment"].snapshot = SimpleNamespace(config_epoch=EPOCH, state_epoch=None)
        kwargs["host_policy"] = HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}), allowed_operations=frozenset({"READ_CLI"})
        )
        return app_class(**kwargs, allow_model_raw_output=True)

    monkeypatch.setattr(runtime, "VerificationCaseApplication", app)
    counts = Counter()
    refs = {}
    spans = []

    def request_window(bounds=None):
        arguments = {"observation_ids": [OBS]}
        if bounds is not None:
            arguments["byte_range"] = bounds
        return "restore_evidence", arguments

    def respond(ctx):
        for event in ctx["events"]:
            if "reviews" in event.get("message", {}):
                refs["report"] = event["message"]["message_id"]
        capability = ctx["capability"]
        counts[capability] += 1
        n = counts[capability]
        feedback = ctx["workbench"]["feedback"]
        if capability == runtime.HVA:
            if n == 1:
                if claim_coverage == "split":
                    return [request_window([10, len(data)])]
                if claim_coverage == "original":
                    return [request_window([0, 10]), request_window([10, len(data)])]
                return [request_window()]
            if claim_coverage and n == 2:
                refs["claim_spans"] = [row["result"]["material_ref"] for row in feedback]
                return [("submit_claims", {"claims": [{
                    "ref": "local:omission",
                    "statement": "The observed configuration supports the stated missing property.",
                    "basis_refs": refs["claim_spans"],
                }]})]
            if n == (3 if claim_coverage else 2):
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                if claim_coverage:
                    [source] = feedback[0]["result"]["claims"]
                    refs["claim"] = source
                else:
                    source = feedback[0]["result"]["material_ref"]
                return [
                    (
                        "report",
                        {
                            "request_id": ctx["inbound"][0],
                            "reviews": [{
                                "target_ref": refs["hypothesis"],
                                "coverage": "FULL_MECHANISM",
                                "verdict": "SUPPORTED",
                                "references": [source],
                                "reason": "The archived configuration supports the stated mechanism.",
                            }],
                        },
                    ),
                    *([("inform", {"receiver": runtime.GDA, "content": "Use my grounded finding.",
                                   "references": [source]})] if claim_coverage else []),
                    runtime.WAIT,
                ]
            raise AssertionError(feedback)

        assert capability == runtime.GDA
        if n == 1:
            captured_config(store, data, command=command, complete=complete, metadata=metadata)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "An explicit configuration problem explains the task.",
                                "rationale": "An exact capture can test this mechanism.",
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                ),
                *(request_window(bounds) for bounds in (windows if windows is not None else [None])),
            ]
        if n == 2:
            assert all(e["outcome"] == "EXECUTED" for e in feedback), feedback
            refs["hypothesis"] = feedback[0]["result"]["hypotheses"][0]
            spans.extend(row["result"]["material_ref"] for row in feedback[1:])
            return [
                (
                    "request",
                    {
                        "receiver": runtime.HVA,
                        "content": "Review the configuration.",
                        "targets": [refs["hypothesis"]],
                    },
                ),
                runtime.WAIT,
            ]
        if n == 3 or n == 4 and correct is not None:
            assert (spans or claim_coverage) and refs["report"]
            anchor = {
                "fault_kind": "MISSING",
                "object": "device configuration",
                "references": [*spans, *([refs["claim"]] if claim_coverage else [])],
            }
            if n == 4:
                assert feedback[0]["outcome"] == "REJECTED"
            anchor.update((alter if n == 3 else correct) or {})
            return [
                (
                    "propose_result",
                    {
                        "kind": "CONCLUDE",
                        "summary": "Configuration caused the recorded problem.",
                        "selected": [
                            {
                                "hypothesis": refs["hypothesis"],
                                "reports": [refs["report"]],
                                "locations": [anchor, dict(anchor, object="Second relevant location")]
                                if two_locations else [anchor],
                            }
                        ],
                        "basis": [refs["claim"]] if claim_coverage else [spans[0]],
                        "explained_symptoms": [dict(symptom="symptom-1",explanation="The recorded operation was blocked.",hypotheses=[refs["hypothesis"]])],
                    },
                )
            ]
        if n == 4 and precheck_error:
            assert feedback[0]["reason_code"] == precheck_error
            assert feedback[0]["detail"][0]["field_path"] == "selected[0].locations[0].references[0]"
            return [runtime.WAIT]
        if n == 4 or n == 5 and correct is not None:
            if feedback[0]["outcome"] == "REJECTED":
                assert not transition
                return [runtime.WAIT]
            assert feedback[0]["outcome"] == "EXECUTED", feedback
            if transition and n == 4:
                with store.transaction() as tx:
                    transition(tx)
            return [
                (
                    "finish",
                    {
                        "content": "End using the configuration source and review.",
                        "references": [feedback[0]["result"]],
                    },
                ),
                runtime.WAIT,
            ]
        return [runtime.WAIT]

    result, wires = await runtime.diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        log = tx.diagnosis_events(runtime.CASE)
        root = tx.execution(runtime.CASE)[0]
        assert any(
            (ref in dict(delivered_messages(tx, runtime.CASE, root))) for ref in [refs["report"]]
        )
        assert tx.get(runtime.CASE).diagnosis_result == result.diagnosis_result
        outcomes = [e for e in log if e["kind"] == "action" and e["name"] == "finish"]
    rejected = [e for e in log if e.get("name") == "propose_result" and e["outcome"] == "REJECTED"]
    if rejected and correct is None:
        assert not outcomes and not any(e["kind"] == "result_proposed" for e in log)
    outcomes = rejected + outcomes
    assert len(wires) >= 6
    return result, outcomes, refs.get("claim_spans", spans)


@pytest.mark.parametrize(
    "data,alter,command,complete,windows,error",
    [
        (CONFIG, {}, "show running-config", True, None, None),
        (CONFIG, {}, "show running-config", True, [[0, 10], [10, len(CONFIG)]], None),
        (
            CONFIG,
            {},
            "show running-config",
            True,
            [[0, 10]],
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {},
            "show running-config",
            True,
            [[0, 10], [11, len(CONFIG)]],
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG + b"vlan 120\nend\n",
            {},
            "show running-config",
            True,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            "<R>display current-configuration\n安全策略\n\t规则 to_internet\nreturn\n<R>".encode(),
            {"object": "安全策略 / 规则 to_internet"},
            "display current-configuration",
            True,
            None,
            None,
        ),
        (CONFIG.removesuffix(b"\n"), {}, "show running-config", True, None, None),
        (
            CONFIG.removesuffix(b"end\n"),
            {},
            "show running-config",
            True,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (CONFIG, {}, "show running-config", False, None, "FAULT_LOCATION_SCOPE_INCOMPLETE"),
        (
            CONFIG,
            {},
            "show running-config | include vlan",
            True,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {
                "fault_kind": "INCORRECT",
                "object": "interface EXAMPLE1",
            },
            "show running-config",
            True,
            None,
            None,
        ),
        (
            CONFIG,
            {
                "fault_kind": "EXTRANEOUS",
                "object": "interface EXAMPLE1",
            },
            "show running-config",
            True,
            None,
            None,
        ),
        (
            CONFIG,
            {
                "fault_kind": "INCORRECT",
                "object": "a source not in the evidence",
                "references": ["span:never-seen"],
            },
            "show running-config",
            True,
            None,
            "DIAGNOSIS_BASIS_NOT_DELIVERED",
        ),
        (
            b"vlan 10\n-- More --\nend\n",
            {},
            "show running-config",
            True,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            b"vlan 10\n[redacted]\nend\n",
            {},
            "show running-config",
            True,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {},
            "show running-config",
            None,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            b"<fixture>display current-configuration\n#\nsysname fixture\n#\nreturn\n<fixture>",
            {},
            "display current-configuration",
            True,
            None,
            None,
        ),
        (
            b"<fixture>display current-configuration\n#\nsysname fixture\n#\n<fixture>",
            {},
            "display current-configuration",
            True,
            None,
            "FAULT_LOCATION_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {"references": ["ev:another-case:raw-cli"]},
            "show running-config",
            True,
            None,
            "DIAGNOSIS_BASIS_NOT_DELIVERED",
        ),
    ],
)
async def test_native_configuration_anchor(
    tmp_path, monkeypatch, data, alter, command, complete, windows, error
):
    store = SQLiteDomainStore(tmp_path / "anchor.db")
    result, [outcome], spans = await runtime_anchor(
        store,
        monkeypatch,
        data=data,
        alter=alter,
        command=command,
        complete=complete,
        windows=windows,
        precheck_error=error if error == "DIAGNOSIS_BASIS_NOT_DELIVERED" else None,
    )
    if error:
        assert outcome["reason_code"] == error
        assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None
    else:
        assert outcome["outcome"] == "ACCEPTED", outcome
        assert result.status == CaseStatus.COMPLETED
        saved = result.diagnosis_result
        [location] = saved.proposal.locations
        assert location.fault_kind == alter.get("fault_kind", "MISSING")
        assert location.references == tuple(spans)
        assert location.object == alter.get("object", "device configuration")
        assert location.device == "EXAMPLE"
        assert set(spans) <= set(saved.source_bindings)
        assert saved.source_bindings[spans[0]].stdout_digest == sha256(data).hexdigest()
        assert sum(source.span.span_id == spans[0] for source in saved.source_bindings.values()) == 1


def test_original_q37_anchor_calls_remain_immutable():
    archive = Path(".anthill/ctbench/20261210-123608-Q37/sdk")
    if not archive.is_dir():
        pytest.skip("Private Q37 SDK evidence is not present")
    from pydantic import ValidationError

    from anthill.case.result_contract import FaultLocation

    for sequence in range(21, 27):
        path = archive / f"{sequence:04d}-response.json"
        raw = path.read_bytes()
        digest = sha256(raw).digest()
        body = json.loads(raw)["body"]
        [call] = body["choices"][0]["message"]["tool_calls"]
        [selected] = json.loads(call["function"]["arguments"])["selected"]
        old = selected["anchor"]
        assert old.get("kind", "CONFIGURATION") == "CONFIGURATION"
        with pytest.raises(ValidationError, match="references"):
            FaultLocation.model_validate(old)
        assert sha256(path.read_bytes()).digest() == digest


@pytest.mark.parametrize("object_name", ["global", "接口缺少属性", "interface EXAMPLE1"])
@pytest.mark.parametrize("attested", [True, False])
async def test_missing_location_cannot_widen_an_adapter_projection(
    tmp_path, monkeypatch, object_name, attested,
):
    store = SQLiteDomainStore(tmp_path / "projection.db")
    result, [outcome], _ = await runtime_anchor(
        store, monkeypatch,
        command="display current-configuration interface EXAMPLE1",
        data=b"interface EXAMPLE1\n\tdescription captured without a device terminator",
        metadata={
            "capture_projection": {"interface": "EXAMPLE1", "complete_view": attested},
            "source_command": "display current-configuration",
        },
        alter={"object": object_name},
    )
    assert outcome["reason_code"] == "FAULT_LOCATION_SCOPE_INCOMPLETE"
    assert result.diagnosis_result is None


async def test_positive_location_keeps_agent_object_and_exact_span_not_host_grammar(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "lines.db")
    result, [outcome], spans = await runtime_anchor(
        store, monkeypatch,
        data=b"\tdescription label\ninterface EXAMPLE1\n description label\nend",
        windows=[[0, len(b"\tdescription label\n")]],
        alter={"fault_kind": "INCORRECT", "object": "不正确的链路说明"},
    )
    assert outcome["outcome"] == "ACCEPTED"
    assert result.status == CaseStatus.COMPLETED
    [location] = result.diagnosis_result.proposal.locations
    assert location.object == "不正确的链路说明"
    assert location.references == tuple(spans)


@pytest.mark.parametrize("split", [False, True])
async def test_claim_location_uses_original_reader_without_grafting_cross_reader_coverage(
    tmp_path, monkeypatch, split,
):
    from anthill.host.history import material_delivered

    store = SQLiteDomainStore(tmp_path / "claim-location.db")
    result, [outcome], spans = await runtime_anchor(
        store, monkeypatch, claim_coverage="split" if split else "original",
        windows=[[0, 10]] if split else [],
        alter={"object": "上游链路欠缺配置属性"},
    )
    with store.transaction(write=False) as tx:
        gda_pins = material_delivered(tx, runtime.CASE, runtime.GDA)
        assert not set(spans).intersection(gda_pins)
    if split:
        assert outcome["reason_code"] == "FAULT_LOCATION_SCOPE_INCOMPLETE"
        assert result.diagnosis_result is None
    else:
        assert result.status == CaseStatus.COMPLETED
        saved = result.diagnosis_result
        [location] = saved.proposal.locations
        [claim] = location.references
        assert claim.startswith("claim:") and claim.endswith("@1")
        assert set(saved.source_bindings) == set(spans)
        index = next(slot for slot in saved.basis_bindings if slot.reference == claim)
        assert set(index.source_refs) == set(spans)
        assert all(saved.source_bindings[span].citation_receipt_ids for span in spans)
        assert not any(pin.startswith("span:") for pin in gda_pins)


async def test_two_locations_freeze_one_shared_source(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "one-source.db")
    result, [outcome], spans = await runtime_anchor(store, monkeypatch, two_locations=True)
    assert outcome["outcome"] == "ACCEPTED"
    saved = result.diagnosis_result
    assert tuple(loc.object for loc in saved.proposal.locations) == (
        "device configuration", "Second relevant location",
    )
    assert saved.proposal.locations[0].references == saved.proposal.locations[1].references
    assert list(saved.source_bindings) == spans
    [indices] = saved.proposal.locations_by_target.values()
    assert indices == (0, 1)
