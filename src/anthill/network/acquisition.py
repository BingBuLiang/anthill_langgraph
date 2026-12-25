"""Device acquisition outcomes before a case-local observation ID is allocated."""

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.evidence.observations import (
    HttpBodyCapture,
    ObservationOrigin,
    ObservationStatus,
    RawOutputRef,
)


def normalize_cli_status(
    status: ObservationStatus, cli_status: str | None, error: str | None,
) -> tuple[ObservationStatus, str | None]:
    """Do not promote an unconfirmed or rejected CLI response to success."""
    if status is not ObservationStatus.SUCCEEDED:
        return status, error
    if cli_status == "OUTPUT_PRESENT" and error is None:
        return status, None
    return ObservationStatus.FAILED, error or cli_status or "CLI_OUTCOME_UNKNOWN"


def classify_origin(source: str | None, command: str, family: str | None = None) -> ObservationOrigin:
    """Classify only reviewed source/command combinations; do not infer from success."""
    if source == "CTBENCH_STATIC_REPLAY":
        if command in {"display current-configuration", "show running-config"} or command.startswith(
            ("display current-configuration ", "show running-config ")
        ):
            return ObservationOrigin.EXPLICIT_CONFIG
        if command in {"ip addr", "ip route", "ip neigh show dev eth0"}:
            return ObservationOrigin.OBSERVED_STATE
    if source == "GNS3_LIVE":
        if family == "running_config_daemon" and command == "show running-config":
            return ObservationOrigin.EXPLICIT_CONFIG
        if (command, family) in {
            ("show", "vpcs_summary"), ("show ip", "vpcs_ip"),
            ("show ip all", "vpcs_ip_all"), ("show ipv6", "vpcs_ipv6"),
            ("show ipv6 all", "vpcs_ipv6_all"), ("show arp", "vpcs_arp"),
            ("show version", "vpcs_version"),
        }:
            return ObservationOrigin.OBSERVED_STATE
    return ObservationOrigin.UNKNOWN


class AcquisitionResult(StrictModel):
    """A real adapter attempt; publication creates the separate observation record."""

    acquisition_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    status: ObservationStatus
    collected_at: AwareDatetime
    origin: ObservationOrigin
    outputs: tuple[RawOutputRef, ...] = ()
    error: str | None = None
    truncated: bool = False
    dispatched: bool | None = None
    cli_status: str | None = None
    archive_error: str | None = None
    http_status: int | None = None
    http_body_capture: HttpBodyCapture | None = None
    initiator: str | None = None
    executor: str | None = None
