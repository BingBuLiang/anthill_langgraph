"""Configuration is an open-world raw observation, with immutable old pins."""

from datetime import UTC, datetime, timedelta

import pytest

from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, supersede_stale_evidence
from anthill.evidence.records import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.status import CoverageCompleteness, EvidenceReadStatus, NegativeProofStatus
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.frr import READ_DEVICE_CONFIG
from anthill.network.raw_outputs import RawOutputError, RawOutputStore
from anthill.network.reads import ReadRequest
from tests.fixtures.config_evidence import SAMPLE_CONFIG, archived_config


def request(section="bgp", device="CE", case_id="case-cfg"):
    return ReadRequest(
        case_id=case_id, device=device, operation=READ_DEVICE_CONFIG,
        args={"section": section}, request_id="cfg-new",
    )


@pytest.mark.parametrize("normalization", [None, "NOT_ATTEMPTED", "READY"])
def test_config_returns_one_raw_locator_for_original_stdout(tmp_path, normalization):
    req = request()
    archive = RawOutputStore(tmp_path / "outputs", req.case_id)
    obs = archived_config(archive, req, normalization_status=normalization)
    interpreter = ObservationInterpreter(containerlab_capabilities())
    result = interpreter.interpret_result(req, obs)
    assert result.status == EvidenceReadStatus.ACQUIRED
    [record] = result.records
    assert record.evidence_id == f"ev:{obs.observation_id}:raw-cli"
    assert interpreter.interpret_result(req, obs).records == (record,)
    assert record.fact["kind"] == "raw_cli"
    assert record.fact["source_operation"] == READ_DEVICE_CONFIG
    assert record.version.config_epoch == "C1"
    assert record.source_span is None and record.source_config_digest is None
    assert result.coverage.completeness == CoverageCompleteness.UNKNOWN
    assert result.coverage.negative_proof == NegativeProofStatus.OPEN_WORLD
    assert not result.coverage.can_prove_absence(result.coverage.domain)
    assert "opaque-vendor" not in record.model_dump_json()
    [ref] = obs.raw_output_refs
    assert archive.read_range(ref.digest, ref.captured_bytes, 0, ref.captured_bytes).data == SAMPLE_CONFIG
    window = archive.read_lines(ref.digest, ref.captured_bytes, 4)
    assert window.start_line == 4
    assert window.data == "hostname 测试\n".encode()


@pytest.mark.parametrize(("data", "status", "cli_status"), [
    (b"", "SUCCEEDED", None),
    (b"% Unknown command", "SUCCEEDED", "COMMAND_ERROR"),
    (b"unauthorized", "PERMISSION_DENIED", None),
])
def test_empty_failed_or_denied_config_does_not_create_evidence(tmp_path, data, status, cli_status):
    req = request()
    archive = RawOutputStore(tmp_path / "outputs", req.case_id)
    obs = archived_config(archive, req, data, status=status, payload={"cli_status": cli_status})
    result = ObservationInterpreter(containerlab_capabilities()).interpret_result(req, obs)
    assert not result.records
    assert result.status != EvidenceReadStatus.ACQUIRED


@pytest.mark.parametrize("mode", [
    "complete", "not_source_complete", "missing_epoch", "wrong_device", "wrong_case",
    "wrong_section", "wrong_executed_command", "older", "truncated", "corrupt_archive",
])
def test_same_attested_complete_scope_alone_supersedes_legacy_source(tmp_path, mode):
    req = request(
        section="all" if mode == "wrong_section" else "bgp",
        device="PE" if mode == "wrong_device" else "CE",
        case_id="other" if mode == "wrong_case" else "case-cfg",
    )
    archive = RawOutputStore(tmp_path / "outputs", req.case_id)
    now = datetime.now(UTC)
    old = EvidenceRecord(
        evidence_id="ev:pre-removal:policy",
        observation_id="obs:pre-removal",
        case_id="case-cfg",
        subject_key="archived:config",
        fact={"kind": "peer_policy_binding", "device": "CE"},
        coverage=Coverage(domain="CE/config/bgp", completeness="COMPLETE", negative_proof="OPEN_WORLD"),
        version=VersionAnchor(observed_at=now, config_epoch="C1", state_epoch="S1"),
        origin="EXPLICIT_CONFIG", capability=READ_DEVICE_CONFIG, parser_version="historical-v1",
        source_config_digest="sha256:" + "1" * 64,
        source_span=ConfigPath(
            blocks=("router bgp 65000",), section="bgp", view="bgpd",
            line_start=1, line_end=1, raw_line_start=2, raw_line_end=2,
        ),
    )
    data = SAMPLE_CONFIG.removesuffix(b"end\n") if mode == "not_source_complete" else SAMPLE_CONFIG
    payload = {
        "missing_epoch": {"config_epoch": None},
        "wrong_executed_command": {"command": "show running-config"},
    }.get(mode, {})
    obs = archived_config(
        archive, req, data,
        collected_at=now + timedelta(seconds=(-1 if mode == "older" else 1)),
        payload=payload, truncated=mode == "truncated",
    )
    if mode == "corrupt_archive":
        [ref] = obs.raw_output_refs
        [blob] = list(tmp_path.rglob(ref.digest))
        blob.write_bytes(b"x" * ref.captured_bytes)
        with pytest.raises(RawOutputError):
            archive.read_capture(ref.digest, ref.captured_bytes, account=lambda _: None)
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(old)
    events = supersede_stale_evidence(
        ledger, case_id=old.case_id, new_records=(), observation=obs,
        read_capture=lambda digest, size: archive.read_capture(digest, size, account=lambda _: None),
    )
    assert ledger.all_for_case(old.case_id) == (old,)
    if mode == "complete":
        [event] = events
        assert event.evidence_id == old.evidence_id
        assert event.related_observation_id == obs.observation_id
        assert not ledger.active_for_case(old.case_id)
    else:
        assert not events and ledger.active_for_case(old.case_id) == (old,)
