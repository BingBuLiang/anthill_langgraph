"""Independent assessment is not authority to borrow someone else's prior raw delivery."""

from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace

from test_configuration_fault_anchor import CONFIG, EPOCH, OBS, captured_config
from test_runtime_evaluation import CASE, HVA, WAIT, OfflineEnvironment, diagnose, feedback_from_wire

from anthill.case.records import CaseStatus
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest, ReadScope


async def test_gda_window_requires_its_own_hva_wire_delivery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "raw-basis.db")
    env = OfflineEnvironment()
    env.snapshot = SimpleNamespace(config_epoch=EPOCH, state_epoch=None)
    refs = {}
    counts = Counter()
    restore = ("restore_evidence", {"observation_ids": [OBS]})

    def evaluate(request_id, content):
        return "evaluate_independently", {
            "request_id": request_id,
            "evaluation": {
                "target_ref": refs["target"],
                "coverage": "FULL_MECHANISM",
                "verdict": "SUPPORTED",
                "references": [refs["span"]],
                "content": content,
            },
        }

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == HVA:
            if n == 1:
                assert refs["span"] not in ctx["workbench"]["material_refs"]
                return [evaluate(ctx["inbound"][0], "A guessed correct ID cannot prove receipt."), restore]
            if n == 2:
                denied, source = feedback
                assert denied["reason_code"] == "EVALUATION_EVIDENCE_DENIED", denied
                assert source["result"]["material_ref"] == refs["span"]
                assert refs["span"] in ctx["workbench"]["material_refs"]
                return [evaluate(ctx["inbound"][0], "The actual input contains the exact archive bytes.")]
            assert n == 3 and feedback[0]["outcome"] == "EXECUTED"
            refs["evaluation"] = feedback[0]["result"]["evaluation_ref"]
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "content": "Independent exact source review complete.",
                        "references": [refs["evaluation"]],
                    },
                ),
                WAIT,
            ]
        if n == 1:
            captured_config(store, CONFIG)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "A configuration record explains the task.",
                                "rationale": "Consider the actual capture.",
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                ),
                restore,
            ]
        if n == 2:
            refs["target"] = feedback[0]["result"]["hypotheses"][0]
            refs["span"] = feedback[1]["result"]["material_ref"]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Review exact configuration.",
                        "references": [refs["target"]],
                    },
                ),
                WAIT,
            ]
        if n == 3:
            return [("propose_result", {"kind": "ABSTAIN", "reason": "No full explanation given."})]
        return [
            (
                "finish",
                {"content": "No formal cause adopted.", "references": [feedback[0]["result"]]},
            )
        ]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        environment=env,
        allow_model_raw_output=True,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}), allowed_operations=frozenset({"READ_CLI"})
        ),
    )
    assert result.status == CaseStatus.ABSTAINED
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        [judgment] = [e for e in log if e["kind"] == "independent_evaluation"]
        recipients = {
            e["actor"]
            for e in log
            if e["kind"] == "material_delivered" and refs["span"] in e["refs"]
        }
        assert len(recipients) == 2 and judgment["actor"] in recipients
        assert judgment["evaluation"]["references"] == [refs["span"]]


async def test_raw_archive_does_not_broaden_an_exact_typed_query(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    n = 0
    submitted = []
    observation_id = "obs:prefix-capture"

    def respond(ctx):
        nonlocal n
        n += 1
        if n == 1:
            # Trusted adapter produced a broader fixture capture than its requested
            # exact selector. The raw archive may be retained for audit, not disclosed.
            raw = b"Other entries outside the requested exact selector.\n"
            digest = store.raw_outputs(CASE).put(raw)
            request = ReadRequest(
                case_id=CASE,
                request_id="fixture-read",
                device="EXAMPLE",
                operation="READ_BGP_ROUTE",
                scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
                args={"prefix": "192.0.2.0/24", "semantics": "exact_prefix"},
            )
            with store.transaction() as tx:
                tx.append_observation(
                    ObservationRecord(
                        case_id=CASE,
                        request_id=request.request_id,
                        observation_id=observation_id,
                        device=request.device,
                        operation=request.operation,
                        status="SUCCEEDED",
                        request=request,
                        collected_at=datetime.now(UTC),
                        raw_archive_status="AVAILABLE",
                        raw_output_refs=(
                            RawOutputRef(
                                stream="stdout",
                                digest=digest,
                                captured_bytes=len(raw),
                                capture_complete=True,
                            ),
                        ),
                        payload={
                            "capture_scope": {
                                "view": "loc_rib",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "capture": "TABLE",
                                "requested_prefix": "192.0.2.0/24",
                                "requested_semantics": "exact_prefix",
                            }
                        },
                    )
                )
            return [("restore_evidence", {"observation_ids": [observation_id]})]
        if n == 2:
            [rejected] = feedback_from_wire(ctx, submitted[-1])
            assert rejected["outcome"] == "REJECTED"
            assert rejected["reason_code"] == "ARCHIVE_SOURCE_UNAVAILABLE"
            assert rejected["guidance"] and "result" not in rejected
        return [WAIT]

    result, wires = await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        allow_model_raw_output=True,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({"READ_BGP_ROUTE"}),
        ),
    )
    assert result.status == CaseStatus.STOPPED
    assert len(wires) >= 2 and "Other entries outside" not in str(submitted)
    with store.transaction(write=False) as tx:
        assert tx.observation(CASE, observation_id) and not tx.spans(CASE)
