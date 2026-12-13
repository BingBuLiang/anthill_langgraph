"""Classify bounded captures using the committed request and adapter metadata."""

from ipaddress import ip_network

from anthill.evidence.status import ObservationStatus
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.frr import READ_BGP_PEER, READ_BGP_ROUTE, READ_DEVICE_CONFIG


def capture_is_exact(observation: ObservationRecord) -> bool:
    """Only admit captures whose physical view is known to match the grant.

    Structured route adapters can collect a peer or entire table and filter it
    afterwards. Their raw bytes must never inherit the filtered request's grant.
    Unknown capture types and missing metadata fail closed.
    """
    request = observation.request
    if request is None or not observation.matches_request(request):
        return False
    if request.operation == READ_DEVICE_CONFIG:
        return (
            request.args == {"section": "bgp"}
            and observation.payload.get("command") == "show running-config bgp"
        )
    if request.operation == READ_BGP_PEER:
        return observation.payload.get("capture_scope") == {
            "capture": "SINGLE_PEER_FAMILY",
            "vrf": request.scope.vrf,
            "afi_safi": request.scope.afi_safi,
            "peer": request.args.get("peer"),
        }
    if request.operation != READ_BGP_ROUTE:
        return False
    capture = observation.payload.get("capture_scope")
    if not isinstance(capture, dict):
        return False
    prefix = request.args.get("prefix")
    try:
        network = ip_network(prefix, strict=True)
    except (ValueError, TypeError):
        return False
    # A host lookup cannot include more specifics. Wider lookups need a proof
    # that this committed stdout contained no additional route entry.
    stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
    contents_are_exact = (
        stdout is not None and stdout.capture_complete is True and not stdout.truncated
        and observation.payload.get("exact_prefix_stdout_digest") == stdout.digest
    )
    return (
        (network.prefixlen == network.max_prefixlen or contents_are_exact)
        and
        isinstance(prefix, str)
        and request.args.get("semantics", "exact_prefix") == "exact_prefix"
        and capture.get("capture") == "PREFIX_AND_MORE_SPECIFICS"
        and capture.get("capture_prefix") == prefix
        and capture.get("requested_prefix") == prefix
        and capture.get("requested_semantics") == "exact_prefix"
        and capture.get("view") == "loc_rib"
        and capture.get("view") == request.scope.table
        and capture.get("vrf") == request.scope.vrf
        and capture.get("afi_safi") == request.scope.afi_safi
        and capture.get("peer") is None
    )


def complete_stdout_digest(observation: ObservationRecord) -> str | None:
    if (
        observation.raw_archive_status != "AVAILABLE"
        or observation.status is not ObservationStatus.SUCCEEDED
        or observation.truncated
    ):
        return None
    return next(
        (
            ref.digest
            for ref in observation.raw_output_refs
            if ref.stream == "stdout" and ref.capture_complete and ref.captured_bytes
        ),
        None,
    )


def capture_within_projection(observation: ObservationRecord) -> bool:
    """A typed selector does not authorize any broader raw output collected by its adapter."""
    return observation.operation not in {READ_BGP_ROUTE, READ_BGP_PEER, READ_DEVICE_CONFIG} or (
        capture_is_exact(observation)
    )
