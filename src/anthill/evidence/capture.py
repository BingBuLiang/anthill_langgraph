"""Classify bounded captures using the committed request and adapter metadata."""

import re

from anthill.evidence.observations import ObservationRecord
from anthill.network.reads import READ_CLI, STATIC_REPLAY_CONFIGURATION


def capture_matches_request(observation: ObservationRecord) -> bool:
    return _executed_cli(observation) is not None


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
    rb"^[ \t]*(?:\*{3,}|\.{3}|(?:Error|Warning):|%[ \t]*(?:Invalid|Unknown|"
    rb"Incomplete|Ambiguous|Error|Unrecognized))[ \t]*.*$|"
    rb"\r(?!\n)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
    re.IGNORECASE | re.MULTILINE,
)


def _executed_cli(source: ObservationRecord) -> str | None:
    request = source.request
    if (
        request is None
        or not source.matches_request(request)
        or source.operation != READ_CLI
        or source.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
    ):
        return None
    command = request.command
    if isinstance(command, str) and source.payload.get("executed_command") == command:
        return command
    return None


def is_configuration_source(source: ObservationRecord) -> bool:
    """Classify the captured read, not the syntax or meaning of its stdout."""
    command = _executed_cli(source)
    return command is not None and (
        source.payload.get("command_family")
        in {
            STATIC_REPLAY_CONFIGURATION,
            "running_config_daemon",
        }
        or (
            source.payload.get("source") == "CTBENCH_STATIC_REPLAY"
            and (
                command in _CONFIG_REPLAY
                or command.startswith(
                    (
                        "display current-configuration ",
                        "show running-config ",
                    )
                )
            )
        )
    )


def configuration_capture(source: ObservationRecord) -> tuple[str | None, bytes | None] | None:
    """Return the attested collection restriction and stdout end marker, if known.

    This does not authorize access. A null restriction denotes a whole-device capture;
    a null end marker denotes a complete projection explicitly attested by the adapter.
    """
    command = _executed_cli(source)
    if command is None:
        return None
    if source.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        if terminal := _CONFIG_REPLAY.get(command):
            return None, terminal
        if command.startswith(_SCOPED_REPLAY):
            interface = command.removeprefix(_SCOPED_REPLAY)
            projection = source.payload.get("capture_projection")
            if (
                interface
                and not any(ch.isspace() for ch in interface)
                and isinstance(projection, dict)
                and projection.get("interface") == interface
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
        and not _PROMPT.fullmatch(line.strip())
        and not re.match(
            rb"(?:(?:<[^>]+>|[\w.:-]+[>#])[ \t]*)?(?:display|show)(?:[ \t]|$)", line.strip(), re.I
        )
        for line in lines
    )
