"""Synthetic configuration captures stored as original stdout bytes."""

from datetime import UTC, datetime

from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.network.frr import compile_read


SAMPLE_CONFIG = """Building configuration...
Current configuration:
!
hostname 测试
opaque-vendor hierarchy # a host does not need to understand this
  nested setting with % placeholders
!
end
""".encode()


def archived_config(archive, request, data=SAMPLE_CONFIG, *, collected_at=None, **updates):
    payload = dict(command=compile_read(request).command, config_epoch="C1", state_epoch="S1")
    payload.update(updates.pop("payload", {}))
    ref = RawOutputRef(
        stream="stdout", digest=archive.put(data), captured_bytes=len(data),
        capture_complete=True,
    )
    return ObservationRecord(
        observation_id=f"obs:{request.request_id}", request_id=request.request_id,
        case_id=request.case_id, device=request.device, operation=request.operation,
        status="SUCCEEDED", collected_at=collected_at or datetime.now(UTC), payload=payload,
        request=request, normalization_status="NOT_ATTEMPTED", raw_archive_status="AVAILABLE",
        raw_output_refs=(ref,),
    ).model_copy(update=updates)
