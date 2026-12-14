"""Literal CLI view boundaries for anchoring explicit configuration, not effective semantics."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from anthill.case.result_contract import ResponseAnchor
from anthill.network.reads import READ_CLI, STATIC_REPLAY_CONFIGURATION
from anthill.evidence.observation_records import ObservationRecord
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
    if source.operation != READ_CLI or source.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}:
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


def config_object_matches(name: str, header: str) -> bool:
    """Accept the exact block locator and existing interface or route-map identifiers."""
    if name == header:
        return True
    family, _, identifier = header.partition(" ")
    return family in {"interface", "route-map"} and bool(identifier) and name == identifier.split()[0]


_QUALIFIED_PREFIXES = frozenset({
    ("ip", "address"), ("ip", "route"), ("ip", "route-static"), ("ipv6", "route"),
    ("ipv6", "route-static"), ("router", "bgp"), ("router", "ospf"), ("vrrp", "vrid"),
})


def is_configuration_source(source: ObservationRecord, explicit_config: bool) -> bool:
    config = (
        explicit_config or source.operation == READ_DEVICE_CONFIG
        or source.payload.get("command_family") in {
            STATIC_REPLAY_CONFIGURATION, "running_config_daemon",
        }
    )
    command = source.payload.get("executed_command", "")
    # Filtered replay stdout is still configuration, not an operating-state source;
    # classification does not imply it is complete enough for a negative citation.
    config = config or (
        source.payload.get("source") == "CTBENCH_STATIC_REPLAY"
        and isinstance(command, str)
        and command.startswith(("display current-configuration ", "show running-config "))
    )
    return config


def require_absent_entry(
    data: bytes, anchor: ResponseAnchor, capture: tuple[str, str | None, bool], issue: Callable,
) -> tuple[ConfigView, str | None]:
    """Match literal entries only in the exact captured view."""
    try:
        scope = configuration_coverage(data, anchor.object, capture)
    except ValueError as exc:
        code = str(exc)
        if code == "SCOPE_INCOMPLETE":
            raise issue(code, "evidence",
                        "The capture is incomplete or restricted to another view. A complete source is required.") from None
        if code in {"SCOPE_NOT_FOUND", "SCOPE_AMBIGUOUS"}:
            raise issue(code, "object", "Identify a unique existing parent view for the missing entry.") from None
        raise
    spec = anchor.expected_spec
    assert spec is not None
    tokens = spec.tokens
    route_prefix = (
        spec.match == "ENTRY_PREFIX" and len(tokens) == 2
        and tokens[0] in {"ip", "ipv6"} and tokens[1] in {"route", "route-static"}
    )
    if route_prefix and scope.path != "global":
        raise issue("SCOPE_INVALID", "object",
                    "For a global route command prefix use exactly 'global' as object with a complete "
                    "configuration. For a scoped entry use its exact parent and identifying tokens.")
    if (
        any(token.lower() in {"unknown", "placeholder", "todo", "tbd"} for token in tokens)
        or (len(tokens) == 1 and spec.match == "ENTRY_PREFIX")
        or (not route_prefix and tuple(t.casefold() for t in tokens) in _QUALIFIED_PREFIXES)
    ):
        raise issue("DESCRIPTOR_UNSUPPORTED", "expected_spec",
                    "Name the explicit entry or an identifying command prefix with literal tokens.")
    for entry in scope.entries or ():
        subject = entry[:len(tokens)] if spec.match == "ENTRY_PREFIX" else entry
        if subject == tokens:
            raise issue("TARGET_PRESENT", "expected_spec",
                        "The explicit target matches an entry in the cited scope; do not mark it missing.")
        if tuple(token.casefold() for token in subject) == tuple(token.casefold() for token in tokens):
            raise issue("DESCRIPTOR_UNSUPPORTED", "expected_spec",
                        "The capture has a case-variant match. Use exact CLI spelling.")
    interface = scope.path.split(" / ")[0].removeprefix("interface ") if (
        scope.path.startswith("interface ")
    ) else None
    # Interface-scoped absence cannot be relabelled as a different interface. An absent
    # interface itself is instead addressed by its exact name in the global descriptor.
    if scope.path == "global" and tokens[0] == "interface" and len(tokens) == 2:
        interface = tokens[1]
    if anchor.fault_port and interface and anchor.fault_port.casefold() != interface.casefold():
        raise issue("LOCATOR_MISMATCH", "fault_port",
                    "Use the interface identified by the configuration scope or explicit missing target.")
    return scope, interface


def match_config_entry(
    anchor: ResponseAnchor, source: ObservationRecord, *, config: bool, lines: list[str] | None,
    blocks: tuple[str, ...], issue: Callable,
) -> str | None:
    """Match exactly one line in its enclosing source block, without inferring semantics."""
    interface = None
    if lines is not None:
        projection = source.payload.get("capture_projection")
        scoped = projection.get("interface") if isinstance(projection, dict) else None
        name = anchor.object.casefold()
        if isinstance(scoped, str) and name not in {scoped.casefold(), f"interface {scoped.casefold()}"}:
            raise issue(
                "RANGE_MISMATCH", "object", anchor.evidence,
                guidance="Select the interface covered by this scoped configuration capture.",
            )
        block = ""
        matched_block = ""
        matches = 0
        for line in lines:
            if line and not line[0].isspace():
                block = line.strip()
            if line.strip() == anchor.entry and (
                not config or scoped or block and config_object_matches(name, block.casefold())
            ):
                matches += 1
                matched_block = block
        if matches != 1:
            raise issue(
                "RANGE_MISMATCH", "entry", anchor.evidence,
                guidance="Choose one exact line inside the delivered source and object scope.",
            )
        if isinstance(scoped, str):
            if anchor.fault_port and anchor.fault_port.casefold() != scoped.casefold():
                raise issue(
                    "LOCATOR_MISMATCH", "fault_port", anchor.fault_port,
                    guidance=f"Use the interface covered by this configuration capture ({scoped}).",
                )
            if config:
                interface = scoped
        elif config and matched_block.casefold().startswith("interface "):
            interface = matched_block.split()[1]
    elif config:
        matched = {block for block in blocks if config_object_matches(anchor.object.casefold(), block.casefold())}
        if anchor.entry not in blocks or not matched:
            raise issue(
                "RANGE_MISMATCH", "entry", anchor.evidence,
                guidance="Select a configuration entry and object covered by this normalized source.",
            )
        # Only an explicit canonical interface path proves the entry belongs to that object.
        if len(matched) == 1 and len(blocks) == 2:
            [block] = matched
            if block.casefold().startswith("interface ") and block != anchor.entry:
                interface = block.split()[1]
    return interface
