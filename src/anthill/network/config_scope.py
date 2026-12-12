"""Literal CLI view boundaries for anchoring explicit configuration, not effective semantics."""

import re
from dataclasses import dataclass

from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord
from anthill.network.capabilities import READ_DEVICE_CONFIG

_WORD = r"[A-Za-z0-9_][A-Za-z0-9_.:/+-]*"
_ROOT_VIEW = re.compile(
    rf"(?:interface {_WORD}|ospf [0-9]+|router (?:bgp|ospf|ospf6)(?: {_WORD})*"
    rf"|vlan [0-9]+|(?:ip vpn-instance|vrf definition|vrf) {_WORD}"
    rf"|route-map {_WORD} (?:permit|deny) [0-9]+)"
)
_CHILD_VIEW = re.compile(rf"(?:address-family|ipv[46]-family)(?: {_WORD})+")
_SCOPE_COMMAND = re.compile(rf"display current-configuration interface ({_WORD})")
_DEVICE_PROMPT = re.compile(rb"(?:<[^<>\s]+>|[\w.:-]+[>#])")
_DAEMON_VIEW = {
    "show running-config bgpd": "router bgp",
    "show running-config ospfd": "router ospf",
    "show running-config ospf6d": "router ospf6",
}


def captured_config_view(source: ObservationRecord) -> tuple[str, str | None, bool] | None:
    """Return source grammar, actual view restriction, and trusted adapter projection flag."""
    request = source.request
    if request is None or not source.matches_request(request):
        return None
    if source.operation == READ_DEVICE_CONFIG:
        if (
            request.args == {"section": "all"}
            and source.payload.get("command") == "show running-config"
        ):
            return "frr", None, False
        if (
            request.args == {"section": "bgp"}
            and source.payload.get("command") == "show running-config bgp"
        ):
            return "frr", "router bgp", False
        return None
    if source.operation != READ_CLI:
        return None
    command = request.args.get("command")
    if not isinstance(command, str) or source.payload.get("executed_command") != command:
        return None
    if source.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        if command == "display current-configuration":
            return "vrp", None, False
        if command == "show running-config":
            return "ios", None, False
        if scoped := _SCOPE_COMMAND.fullmatch(command):
            projection = source.payload.get("capture_projection")
            if (
                isinstance(projection, dict)
                and projection.get("interface") == scoped[1]
                and projection.get("complete_view") is True
                and source.payload.get("source_command") == "display current-configuration"
            ):
                return "vrp", f"interface {scoped[1]}", True
    if (
        source.payload.get("platform") == "frr"
        and source.payload.get("command_family") == "running_config_daemon"
        and (view := _DAEMON_VIEW.get(command))
    ):
        return "frr", view, False
    return None


@dataclass(frozen=True)
class ConfigView:
    path: str
    start: int
    end: int
    entries: tuple[tuple[str, ...], ...] | None


def configuration_coverage(
    data: bytes,
    scope: str,
    capture: tuple[str, str | None, bool],
) -> ConfigView:
    """Require real source coverage. Lexical interpretation is optional."""
    grammar, restriction, projected = capture
    separator, terminator = ("#", "return") if grammar == "vrp" else ("!", "end")
    # Check capture boundaries independently of optional lexical parsing.
    raw_lines = [line.rstrip() for line in data.splitlines() if line.strip()]
    if raw_lines and _DEVICE_PROMPT.fullmatch(raw_lines[-1]):
        raw_lines.pop()
    if not raw_lines or (not projected and (
        raw_lines[-1] != terminator.encode() or raw_lines.count(terminator.encode()) != 1
    )) or re.search(rb"--\s*more\s*--|\[(?:omitted|redacted)\]|<redacted>", data, re.I):
        raise ValueError("SCOPE_INCOMPLETE")
    coordinates = tuple(" ".join(part.split()) for part in scope.split(" / "))
    if coordinates == ("global",):
        coordinates = ()
    if restriction and (
        not coordinates or not (
            coordinates[0] == restriction
            or (not projected and coordinates[0].startswith(restriction + " "))
        )
    ):
        raise ValueError("SCOPE_INCOMPLETE")
    if projected:
        roots = [line.strip() for line in data.splitlines()
                 if line.strip() and not line.startswith((b" ", b"#", b"!"))]
        if not restriction or roots != [restriction.encode()]:
            raise ValueError("SCOPE_INCOMPLETE")
    try:
        return explicit_config_view(data, coordinates, separator, terminator)
    except ValueError as exc:
        if str(exc) not in {"UNSUPPORTED", "SCOPE_UNSUPPORTED"}:
            raise
        # This covers the capture only. No parsed subrange or empty view is asserted.
        return ConfigView(scope, 0, len(data), None)


def explicit_config_view(
    data: bytes, coordinates: tuple[str, ...], separator: str, terminator: str,
) -> ConfigView:
    """Extract literal lines only when the view grammar is understood."""
    # These CLI forms have no implicit newline joining or quoted token normalization here.
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("UNSUPPORTED") from exc
    if (
        any(ord(ch) < 32 and ch not in "\n\r\t" or ord(ch) == 127 for ch in text)
        or "\r" in text.replace("\r\n", "")
    ):
        raise ValueError("SCOPE_INCOMPLETE")
    lines = text.splitlines(keepends=True)
    if "\t" in text:
        raise ValueError("UNSUPPORTED")
    if coordinates and (
        not _ROOT_VIEW.fullmatch(coordinates[0])
        or any(not _CHILD_VIEW.fullmatch(part) for part in coordinates[1:])
    ):
        raise ValueError("SCOPE_UNSUPPORTED")
    entries: dict[tuple[str, ...], list[tuple[str, ...]]] = {(): []}
    spans: dict[tuple[str, ...], list[list[int]]] = {}
    stack: list[tuple[int, str, list[int]]] = []
    child_indents: dict[tuple[str, ...], int] = {}
    offset = 0
    for raw in lines:
        start, offset = offset, offset + len(raw)
        stripped = raw.strip()
        if (offset == len(data) and _DEVICE_PROMPT.fullmatch(stripped.encode("ascii"))) or (
            start == 0 and re.fullmatch(r"<[^>]+>\s*display current-configuration(?: .*)?", stripped)
        ):
            continue
        if not stripped:
            continue
        if stripped == separator or stripped == terminator:
            if raw[0] != " ":
                for _, _, bounds in stack:
                    bounds[1] = start
                stack.clear()
            continue
        if stripped.startswith(("#", "!")):
            continue
        if stripped in {"Building configuration...", "Current configuration:"} or re.fullmatch(
            r"Current configuration : [0-9]+ bytes",
            stripped,
        ):
            if stack or entries[()]:
                raise ValueError("UNSUPPORTED")
            continue
        if any(ch in stripped for ch in ("'", '"', "\\", "\x00")) or re.search(
            r"--\s*more\s*--|<[^>]+>|\*\*\*|\[\s*(?:redacted|omitted)\s*\]|"
            r"^(?:banner\b|%|Error:|Warning:|Info:|\.{3})",
            stripped,
            re.I,
        ):
            raise ValueError("UNSUPPORTED")
        indent = len(raw) - len(raw.lstrip(" "))
        parts = tuple(stripped.split())
        header = " ".join(parts)
        while stack and indent <= stack[-1][0]:
            _, _, bounds = stack.pop()
            bounds[1] = start
        if indent and not stack:
            raise ValueError("UNSUPPORTED")
        parent = tuple(item[1] for item in stack)
        if child_indents.setdefault(parent, indent) != indent:
            # Do not guess unknown nesting or a wrapped row.
            raise ValueError("UNSUPPORTED")
        entries.setdefault(parent, []).append(parts)
        if (not indent and _ROOT_VIEW.fullmatch(header)) or (
            indent and _CHILD_VIEW.fullmatch(header)
        ):
            path = (*parent, header)
            bounds = [start, len(data)]
            spans.setdefault(path, []).append(bounds)
            stack.append((indent, header, bounds))
        elif not indent:
            # A lexical boundary for unselected vendor views; never allow naming such a scope.
            stack.append((indent, header, [start, len(data)]))

    roots = entries[()]
    if not roots:
        raise ValueError("SCOPE_INCOMPLETE")
    # Duplicate ancestors make even a unique-looking child ambiguous.
    for i in range(1, len(coordinates) + 1):
        candidates = spans.get(coordinates[:i], ())
        if not candidates:
            raise ValueError("SCOPE_NOT_FOUND")
        if len(candidates) != 1:
            raise ValueError("SCOPE_AMBIGUOUS")
    start, end = spans[coordinates][0] if coordinates else (0, len(data))
    return ConfigView(
        " / ".join(coordinates) or "global",
        start,
        end,
        tuple(entries.get(coordinates, ())),
    )
