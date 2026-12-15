"""Configuration is an open-world raw observation, with immutable old pins."""

import pytest

from anthill.evidence.pool import register_span
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_DEVICE_CONFIG
from anthill.network.raw_outputs import RawOutputStore
from anthill.network.reads import ReadRequest
from tests.fixtures.config_evidence import SAMPLE_CONFIG, archived_config


def request(section="bgp", device="CE", case_id="case-cfg"):
    return ReadRequest(
        case_id=case_id,
        device=device,
        operation=READ_DEVICE_CONFIG,
        args={"section": section},
        request_id="cfg-new",
    )


def test_original_config_and_multibyte_line_roundtrip(tmp_path):
    req = request()
    archive = RawOutputStore(tmp_path / "outputs", req.case_id)
    obs = archived_config(archive, req)
    assert obs.version.config_epoch == "C1"
    assert "opaque-vendor" not in obs.model_dump_json()
    [ref] = obs.raw_output_refs
    assert (
        archive.read_range(ref.digest, ref.captured_bytes, 0, ref.captured_bytes).data
        == SAMPLE_CONFIG
    )
    window = archive.read_lines(ref.digest, ref.captured_bytes, 4)
    assert window.start_line == 4
    assert window.data == "hostname 测试\n".encode()


@pytest.mark.parametrize(
    ("data", "status", "cli_status"),
    [
        (b"", "SUCCEEDED", None),
        (b"% Unknown command", "SUCCEEDED", "COMMAND_ERROR"),
        (b"unauthorized", "PERMISSION_DENIED", None),
    ],
)
def test_empty_failed_or_denied_config_does_not_create_evidence(tmp_path, data, status, cli_status):
    req = request()
    archive = RawOutputStore(tmp_path / "outputs", req.case_id)
    obs = archived_config(archive, req, data, status=status, payload={"cli_status": cli_status})
    assert not obs.usable_stdout


@pytest.mark.parametrize(
    "defect",
    [None, "partial", "truncated", "failed", "denied", "digest", "terminator", "gap", "unknown"],
)
def test_whole_capture_coverage_requires_verified_contiguous_bytes(tmp_path, defect):
    from anthill.evidence.coverage import complete_configuration_coverage
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "config.db")
    archive_case(store)
    req = request(section="bgp" if defect == "partial" else "all", case_id="case:access")
    data = SAMPLE_CONFIG.removesuffix(b"end\n") if defect == "terminator" else SAMPLE_CONFIG
    archive = store.raw_outputs(req.case_id)
    obs = archived_config(archive, req, data)
    with store.transaction() as tx:
        row = tx.register_observation(obs)
        (raw,) = row.raw_output_refs
        assert not tx.spans(row.case_id)
        first = register_span(tx, row.case_id, row.observation_id, raw, 0, data[:10])
        start = 11 if defect == "gap" else 10
        second = register_span(tx, row.case_id, row.observation_id, raw, start, data[start:])
        if defect in {"failed", "denied", "truncated"}:
            fields = (
                {"truncated": True}
                if defect == "truncated"
                else {"status": "FAILED" if defect == "failed" else "PERMISSION_DENIED"}
            )
            row = row.model_copy(update=fields)
        if defect == "digest":
            second = second.model_copy(update={"slice_digest": "0" * 64})
        epoch = None if defect == "unknown" else "C1"
        assert complete_configuration_coverage(
            row,
            [first, second],
            epoch,
            lambda digest, size: archive.read_capture(digest, size, account=lambda _: None),
        ) is (defect is None)
