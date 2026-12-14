"""Classify bounded captures using the committed request and adapter metadata."""

import re
from ipaddress import ip_network

from anthill.evidence.status import ObservationStatus
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.frr import READ_BGP_PEER, READ_BGP_ROUTE, READ_DEVICE_CONFIG
from anthill.network.reads import READ_CLI, STATIC_REPLAY_CONFIGURATION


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


_CONFIG_REPLAY = {
    "display current-configuration": b"return",
    "show running-config": b"end",
}
_DAEMON_SCOPE = {
    "show running-config bgpd": "router bgp",
    "show running-config ospfd": "router ospf",
    "show running-config ospf6d": "router ospf6",
}
_SCOPED_REPLAY = "display current-configuration interface "
_PROMPT = re.compile(rb"(?:<[^<>\s]+>|[\w.:-]+[>#])")
_INCOMPLETE_CAPTURE = re.compile(
    rb"--\s*more\s*--|\[\s*(?:omitted|redacted|truncated)\s*\]|<redacted>|"
    rb"^[ \t]*(?:\*{3,}|\.{3}|(?:Error|Warning):)[ \t]*.*$|"
    rb"\r(?!\n)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
    re.IGNORECASE | re.MULTILINE,
)


def _executed_cli(source: ObservationRecord) -> str | None:
    request = source.request
    if (
        request is None or not source.matches_request(request) or source.operation != READ_CLI
        or source.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
    ):
        return None
    command = request.args.get("command")
    if isinstance(command, str) and source.payload.get("executed_command") == command:
        return command
    return None


def is_configuration_source(source: ObservationRecord, explicit_config: bool) -> bool:
    """Classify the captured read, not the syntax or meaning of its stdout."""
    if explicit_config or source.operation == READ_DEVICE_CONFIG:
        return True
    command = _executed_cli(source)
    return command is not None and (
        source.payload.get("command_family") in {
            STATIC_REPLAY_CONFIGURATION, "running_config_daemon",
        }
        or (
            source.payload.get("source") == "CTBENCH_STATIC_REPLAY"
            and (command in _CONFIG_REPLAY or command.startswith((
                "display current-configuration ", "show running-config ",
            )))
        )
    )


def configuration_capture(source: ObservationRecord) -> tuple[str | None, bytes | None] | None:
    """Return the attested collection restriction and stdout end marker, if known.

    This does not authorize access. A null restriction denotes a whole-device capture;
    a null end marker denotes a complete projection explicitly attested by the adapter.
    """
    request = source.request
    if request is None or not source.matches_request(request):
        return None
    if source.operation == READ_DEVICE_CONFIG:
        if (request.args == {"section": "all"}
                and source.payload.get("command") == "show running-config"):
            return None, b"end"
        if capture_is_exact(source):
            return "router bgp", b"end"
        return None
    command = _executed_cli(source)
    if source.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        if terminal := _CONFIG_REPLAY.get(command):
            return None, terminal
        if command and command.startswith(_SCOPED_REPLAY):
            interface = command.removeprefix(_SCOPED_REPLAY)
            projection = source.payload.get("capture_projection")
            if (
                interface and not any(ch.isspace() for ch in interface)
                and isinstance(projection, dict) and projection.get("interface") == interface
                and projection.get("complete_view") is True
                and source.payload.get("source_command") == "display current-configuration"
            ):
                return f"interface {interface}", None
    if (
        source.payload.get("platform") == "frr"
        and source.payload.get("command_family") == "running_config_daemon"
        and (scope := _DAEMON_SCOPE.get(command))
    ):
        return scope, b"end"
    return None


def configuration_capture_complete(data: bytes, terminator: bytes | None) -> bool:
    """Check collection framing only, after archive authenticity and scope checks."""
    if _INCOMPLETE_CAPTURE.search(data):
        return False
    lines = [line.rstrip() for line in data.splitlines() if line.strip()]
    if lines and _PROMPT.fullmatch(lines[-1]):
        lines.pop()
    if terminator is not None:
        if not lines or lines[-1] != terminator or lines.count(terminator) != 1:
            return False
        lines.pop()
    # A prompt, command echo, and adapter framing alone are not an observation.
    return any(
        line.strip() not in {b"!", b"#", b"Building configuration...", b"Current configuration:"}
        and not re.fullmatch(rb"Current configuration *: *[0-9]+ bytes", line.strip())
        and not re.match(rb"<[^>]+>[ \t]*(?:display|show)(?:[ \t]|$)", line.strip())
        for line in lines
    )
