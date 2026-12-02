"""Assignment-local registration of newly committed observation versions."""

from ipaddress import ip_network

from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord


def _capture_is_exact(request: ReadRequest, observation: ObservationRecord) -> bool:
    """Only admit captures whose physical view is known to match the grant.

    Structured route adapters can collect a peer or entire table and filter it
    afterwards. Their raw bytes must never inherit the filtered request's grant.
    Unknown capture types and missing metadata fail closed.
    """
    if request.operation != "READ_BGP_ROUTE":
        return False
    capture = observation.payload.get("capture_scope")
    if not isinstance(capture, dict):
        return False
    prefix = request.args.get("prefix")
    try:
        network = ip_network(prefix, strict=True)
    except (ValueError, TypeError):
        return False
    # A host lookup can only return the host route within the requested range.
    if network.prefixlen != network.max_prefixlen:
        return False
    return (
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


class VerificationMaterialRegistry:
    def __init__(self, assignment_ref: str) -> None:
        self.assignment_ref = assignment_ref
        self._versions: dict[str, str] = {}

    def register(self, request: ReadRequest, observation: ObservationRecord) -> None:
        if (
            request.task_ref != self.assignment_ref
            or observation.request != request
            or not observation.matches_request(request)
            or not _capture_is_exact(request, observation)
        ):
            return
        self._versions[observation.observation_id] = observation.model_dump_json()

    def contains(self, observation: ObservationRecord) -> bool:
        return self._versions.get(observation.observation_id) == observation.model_dump_json()

    @staticmethod
    def exact_capture(observation: ObservationRecord) -> bool:
        request = observation.request
        return (
            request is not None
            and observation.matches_request(request)
            and _capture_is_exact(request, observation)
        )
