"""Configuration-anchor semantics through the actual Case, SQLite and SDK wire."""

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


def captured_config(store, data, *, command="show running-config", complete=True):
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
    alter=None,
    windows=None,
    precheck_error=None,
    transition=None,
    correct=None,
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
                return [request_window()]
            if n == 2:
                assert feedback[0]["outcome"] == "EXECUTED", feedback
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
                    runtime.WAIT,
                ]
            raise AssertionError(feedback)

        assert capability == runtime.GDA
        if n == 1:
            captured_config(store, data, command=command, complete=complete)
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
                *(request_window(bounds) for bounds in windows or [None]),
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
                        "references": [refs["hypothesis"]],
                    },
                ),
                runtime.WAIT,
            ]
        if n == 3 or n == 4 and correct is not None:
            assert spans and refs["report"]
            anchor = {
                "device": "EXAMPLE",
                "kind": "CONFIGURATION",
                "fault_kind": "MISSING",
                "object": "global",
                "entry": None,
                "evidence": spans[0],
                "expected_spec": {"match": "EXACT_ENTRY", "tokens": ["vlan", "120"]},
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
                                "anchors": [anchor],
                            }
                        ],
                        "basis": [spans[0]],
                        "explained_symptoms": [dict(symptom="symptom-1",explanation="The recorded operation was blocked.",hypotheses=[refs["hypothesis"]])],
                    },
                )
            ]
        if n == 4 and precheck_error:
            assert feedback[0]["reason_code"] == precheck_error
            assert feedback[0]["detail"][0]["field_path"] == "selected[0].anchors[0].evidence"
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
    return result, outcomes, spans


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
            "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {},
            "show running-config",
            True,
            [[0, 10], [11, len(CONFIG)]],
            "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG + b"vlan 120\nend\n",
            {},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
        ),
        (
            b"vlan 120\nend\n",
            {},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_TARGET_PRESENT",
        ),
        (CONFIG.removesuffix(b"\n"), {}, "show running-config", True, None, None),
        (
            CONFIG.removesuffix(b"end\n"),
            {},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
        ),
        (CONFIG, {}, "show running-config", False, None, "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE"),
        (
            CONFIG,
            {},
            "show running-config | include vlan",
            True,
            None,
            "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {"object": "interface OTHER"},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_SCOPE_NOT_FOUND",
        ),
        (
            CONFIG,
            {"object": "interface EXAMPLE1", "fault_port": "OTHER"},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_LOCATOR_MISMATCH",
        ),
        (
            CONFIG,
            {
                "fault_kind": "INCORRECT",
                "entry": "description archive-label",
                "expected_spec": None,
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
                "entry": "description archive-label",
                "expected_spec": None,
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
                "entry": "description invented",
                "expected_spec": None,
                "object": "interface EXAMPLE1",
            },
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_RANGE_MISMATCH",
        ),
        (
            CONFIG,
            {"expected_spec": {"match": "EXACT_ENTRY", "tokens": ["ospf", "1"]}},
            "show running-config",
            True,
            None,
            None,
        ),
        (
            CONFIG,
            {"expected_spec": {"match": "EXACT_ENTRY", "tokens": ["vlan", "10"]}},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_TARGET_PRESENT",
        ),
        (
            CONFIG,
            {"expected_spec": {"match": "EXACT_ENTRY", "tokens": ["vlan", "unknown"]}},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_DESCRIPTOR_UNSUPPORTED",
        ),
        (
            b"ip route 192.0.2.0/24 Null0\nend\n",
            {"expected_spec": {"match": "ENTRY_PREFIX", "tokens": ["ip", "route"]}},
            "show running-config",
            True,
            None,
            "CONFIGURATION_ANCHOR_TARGET_PRESENT",
        ),
        (
            CONFIG,
            {"expected_spec": {"match": "ENTRY_PREFIX", "tokens": ["ip", "route"]}},
            "show running-config",
            True,
            None,
            None,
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
            "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE",
        ),
        (
            CONFIG,
            {"evidence": "ev:another-case:raw-cli"},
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
        [binding] = result.diagnosis_result.anchor_bindings
        assert binding.fault_kind == (alter.get("fault_kind") or "MISSING")
        assert binding.span.span_id == spans[0]
        assert binding.stdout_digest == sha256(data).hexdigest()


def test_original_q37_anchor_calls_remain_immutable():
    archive = Path(".anthill/ctbench/20261210-123608-Q37/sdk")
    if not archive.is_dir():
        pytest.skip("Private Q37 SDK evidence is not present")
    from pydantic import ValidationError

    from anthill.case.result_contract import ResponseAnchor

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


@pytest.mark.parametrize(("scope", "tokens", "field"), [
    ("current-configuration (global)", ["ip", "route-static"], "object"),
    ("global", ["route-static"], "expected_spec"),
    ("global", ["ip", "route-static"], None),
])
async def test_route_prefix_scope_feedback(tmp_path, monkeypatch, scope, tokens, field):
    store = SQLiteDomainStore(tmp_path / "prefix.db")
    result, [outcome], _ = await runtime_anchor(
        store, monkeypatch, command="display current-configuration",
        data=b"sysname R\n#\nreturn\n",
        alter={"object": scope, "expected_spec": {"match": "ENTRY_PREFIX", "tokens": tokens}},
    )
    if field:
        assert outcome["detail"][0]["field_path"] == f"selected[0].anchors[0].{field}"
        assert result.status == CaseStatus.STOPPED
    else:
        assert result.status == CaseStatus.COMPLETED
