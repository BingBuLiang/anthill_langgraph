r"""Platform-level Command Safety Policy for general-purpose `READ_CLI` observation.

Separates platform execution safety from business `CapabilityRegistry` semantics:
- `CapabilityRegistry` defines structured business operations, schemas, and parsers.
- `CommandSafetyPolicy` defines deterministic, fail-closed read-only CLI admission
  for supported platforms without requiring any business Capability or Parser.

This module belongs to the trusted host/gateway boundary. Agent `purpose`, external
skills, and device outputs can never modify or expand this policy.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

from anthill.network.errors import CliCommandDenied

FRR_CLI_POLICY_VERSION = "frr-cli-safety-v1"
FRR_PLATFORM = "frr"

_MAX_COMMAND_CHARS = 256
_FORBIDDEN_CHARS = frozenset(";|&><`$(){}\\\'\"*?~!#")
_VRF_TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_IFNAME_TOKEN = re.compile(r"^[A-Za-z0-9._:/-]{1,32}$")
_NAME_TOKEN = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")

_MODE_SWITCH_OR_WRITE_HEADS = frozenset({
    "configure", "conf", "enable", "disable", "end", "exit", "quit",
    "write", "copy", "delete", "erase", "reload", "reboot", "shutdown",
    "no", "clear", "debug", "undebug", "terminal", "ping", "traceroute",
    "tracepath", "mtr", "ssh", "telnet", "bash", "sh", "shell", "sudo",
    "su", "do", "set", "unset", "exec", "python", "python3", "perl",
    "curl", "wget", "nc", "ncat", "tcpdump", "ip", "vtysh",
})

_SENSITIVE_SHOW_TARGETS = frozenset({
    "running-config", "startup-config", "aaa", "users", "user", "line",
    "ssh", "crypto", "key", "snmp", "tacacs", "radius", "password",
    "passwords", "secret", "secrets", "license",
})

_SAFE_RUNNING_CONFIG_SECTIONS = frozenset({"bgpd", "ospfd", "ospf6d", "zebra"})
_ROUTE_PROTOCOL_FILTERS = frozenset({"ospf", "ospf6", "bgp", "connected", "static", "kernel"})
_OSPF_DB_TYPES = frozenset({
    "router", "network", "summary", "asbr-summary", "external", "nssa-external",
})


@dataclass(frozen=True, slots=True)
class CliAdmissionDecision:
    """Deterministic admission result from `CommandSafetyPolicy`."""

    admitted: bool
    platform: str | None
    policy_version: str
    requested_command: str
    normalized_command: str | None = None
    argv: tuple[str, ...] | None = None
    output_format: Literal["json", "text"] | None = None
    command_family: str | None = None
    reason_code: str = "ADMITTED"
    reason: str = "Command admitted by platform safety policy"


def _is_ip_or_prefix(token: str, *, version: Literal[4, 6] | None = None) -> bool:
    try:
        if "/" in token:
            net = ipaddress.ip_network(token, strict=False)
            return version is None or net.version == version
        addr = ipaddress.ip_address(token)
        return version is None or addr.version == version
    except ValueError:
        return False


def _consume_json_tail(tokens: list[str]) -> tuple[list[str], Literal["json", "text"]]:
    if tokens and tokens[-1] == "json":
        return tokens[:-1], "json"
    return tokens, "text"


def _match_frr_command(
    tokens: list[str],
) -> tuple[str, Literal["json", "text"]] | None:
    """Match tokenized FRR `show` command against reviewed read-only grammars.

    No abbreviations (e.g. `sh`, `neigh`) are accepted. Returns
    `(command_family, output_format)` or `None` if not in any reviewed family.
    """
    if not tokens or tokens[0] != "show":
        return None
    if tokens == ["show", "version"]:
        return ("system_version", "text")
    if tokens == ["show", "daemons"]:
        return ("system_daemons", "text")
    if (
        len(tokens) == 3
        and tokens[1] == "running-config"
        and tokens[2] in _SAFE_RUNNING_CONFIG_SECTIONS
    ):
        return ("running_config_daemon", "text")

    body, fmt = _consume_json_tail(tokens[1:])
    if not body:
        return None

    # show interface [brief | <ifname>] [json]
    if body[0] == "interface":
        if len(body) == 1:
            return ("interface", fmt)
        if len(body) == 2 and (body[1] == "brief" or _IFNAME_TOKEN.fullmatch(body[1])):
            return ("interface", fmt)
        return None

    # show route-map [<name>] [json]
    if body[0] == "route-map":
        if len(body) == 1:
            return ("route_map", fmt)
        if len(body) == 2 and _NAME_TOKEN.fullmatch(body[1]):
            return ("route_map", fmt)
        return None

    # show ip prefix-list [<name>] [json]
    if len(body) >= 2 and body[:2] == ["ip", "prefix-list"]:
        if len(body) == 2:
            return ("prefix_list", fmt)
        if len(body) == 3 and _NAME_TOKEN.fullmatch(body[2]):
            return ("prefix_list", fmt)
        return None

    # show ip ospf ...
    if len(body) >= 2 and body[:2] == ["ip", "ospf"]:
        rest = body[2:]
        if not rest:
            return ("ospf_summary", fmt)
        if len(rest) == 2 and rest[0] == "vrf" and _VRF_TOKEN.fullmatch(rest[1]):
            return ("ospf_summary", fmt)
        if rest[0] == "neighbor":
            n_rest = rest[1:]
            if not n_rest:
                return ("ospf_neighbor", fmt)
            if len(n_rest) == 1 and (
                n_rest[0] in {"detail", "all"} or _is_ip_or_prefix(n_rest[0], version=4)
            ):
                return ("ospf_neighbor", fmt)
            return None
        if rest[0] == "interface":
            i_rest = rest[1:]
            if not i_rest:
                return ("ospf_interface", fmt)
            if len(i_rest) == 1 and _IFNAME_TOKEN.fullmatch(i_rest[0]):
                return ("ospf_interface", fmt)
            return None
        if rest[0] == "database":
            d_rest = rest[1:]
            if not d_rest:
                return ("ospf_database", fmt)
            if len(d_rest) == 1 and d_rest[0] in _OSPF_DB_TYPES:
                return ("ospf_database", fmt)
            return None
        if rest == ["route"]:
            return ("ospf_route", fmt)
        return None

    # show ip route / show ipv6 route
    if len(body) >= 2 and body[:2] in (["ip", "route"], ["ipv6", "route"]):
        version: Literal[4, 6] = 4 if body[0] == "ip" else 6
        family = "ip_route" if version == 4 else "ipv6_route"
        rest = body[2:]
        if len(rest) >= 2 and rest[0] == "vrf" and _VRF_TOKEN.fullmatch(rest[1]):
            rest = rest[2:]
        if not rest:
            return (family, fmt)
        if len(rest) == 1 and (
            rest[0] in _ROUTE_PROTOCOL_FILTERS or _is_ip_or_prefix(rest[0], version=version)
        ):
            return (family, fmt)
        return None

    # show bgp [vrf <vrf>] [ipv4|ipv6 [unicast]] summary|neighbors [<ip>] [json]
    if body[0] == "bgp":
        rest = body[1:]
        if len(rest) >= 2 and rest[0] == "vrf" and _VRF_TOKEN.fullmatch(rest[1]):
            rest = rest[2:]
        if len(rest) >= 2 and rest[0] in {"ipv4", "ipv6"} and rest[1] == "unicast":
            rest = rest[2:]
        elif rest and rest[0] in {"ipv4", "ipv6"}:
            rest = rest[1:]
        if rest == ["summary"]:
            return ("bgp_summary", fmt)
        if rest and rest[0] == "neighbors":
            if len(rest) == 1:
                return ("bgp_neighbors", fmt)
            if len(rest) == 2 and _is_ip_or_prefix(rest[1]):
                return ("bgp_neighbors", fmt)
        return None

    return None


class CommandSafetyPolicy:
    """Platform-aware deterministic CLI safety policy (fail-closed)."""

    def __init__(
        self,
        *,
        supported_platforms: frozenset[str] = frozenset({FRR_PLATFORM}),
        policy_version: str = FRR_CLI_POLICY_VERSION,
    ) -> None:
        self.supported_platforms = frozenset(p.lower() for p in supported_platforms)
        self.policy_version = policy_version

    def admit(
        self, *, platform: str | None, command: str, device: str | None = None,
    ) -> CliAdmissionDecision:
        """Deterministically admit or deny a raw CLI command for a platform."""
        if not isinstance(command, str):
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=str(command),
                reason_code="INVALID_COMMAND",
                reason="Command must be a string",
            )
        raw = command.strip()
        if not raw:
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="EMPTY_COMMAND",
                reason="Command must not be empty",
            )
        if len(raw) > _MAX_COMMAND_CHARS:
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="COMMAND_TOO_LONG",
                reason=f"Command exceeds {_MAX_COMMAND_CHARS} characters",
            )
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ord(ch) > 0x7E for ch in raw):
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="UNSAFE_SYNTAX",
                reason="Control, newline, tab, or non-ASCII characters are forbidden",
            )
        if any(ch in _FORBIDDEN_CHARS for ch in raw):
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="UNSAFE_SYNTAX",
                reason="Shell metacharacters, pipes, redirects, and chaining are forbidden",
            )

        tokens = raw.split(" ")
        if any(not tok for tok in tokens):
            # Normalize multiple spaces only after checking no forbidden whitespace exists
            tokens = [tok for tok in tokens if tok]
        normalized = " ".join(tokens)

        head = tokens[0].lower()
        if head in _MODE_SWITCH_OR_WRITE_HEADS:
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="MODE_SWITCH_OR_WRITE_DENIED",
                reason=f"Command head {tokens[0]!r} is not an allowed read-only command",
            )
        if tokens[0] != "show":
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="COMMAND_FAMILY_DENIED",
                reason="Only reviewed full 'show ...' read-only commands are permitted",
            )
        if len(tokens) >= 2 and tokens[1].lower() in _SENSITIVE_SHOW_TARGETS:
            if not (
                len(tokens) == 3
                and tokens[1] == "running-config"
                and tokens[2] in _SAFE_RUNNING_CONFIG_SECTIONS
            ):
                return CliAdmissionDecision(
                    admitted=False,
                    platform=platform,
                    policy_version=self.policy_version,
                    requested_command=command,
                    reason_code="SENSITIVE_COMMAND_DENIED",
                    reason=f"Sensitive or unbounded show target {tokens[1]!r} is denied",
                )

        norm_platform = platform.lower() if platform else None
        if norm_platform is None or norm_platform not in self.supported_platforms:
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command,
                reason_code="UNSUPPORTED_PLATFORM",
                reason=f"Platform {platform!r} is not supported for read_cli",
            )

        if norm_platform == FRR_PLATFORM:
            matched = _match_frr_command(tokens)
            if matched is None:
                return CliAdmissionDecision(
                    admitted=False,
                    platform=norm_platform,
                    policy_version=self.policy_version,
                    requested_command=command,
                    reason_code="COMMAND_FAMILY_DENIED",
                    reason=f"Command {normalized!r} is outside reviewed FRR read-only families",
                )
            family, output_format = matched
            return CliAdmissionDecision(
                admitted=True,
                platform=norm_platform,
                policy_version=self.policy_version,
                requested_command=command,
                normalized_command=normalized,
                argv=("vtysh", "-c", normalized),
                output_format=output_format,
                command_family=family,
                reason_code="ADMITTED",
                reason="Command admitted by FRR read-only safety policy",
            )

        return CliAdmissionDecision(
            admitted=False,
            platform=norm_platform,
            policy_version=self.policy_version,
            requested_command=command,
            reason_code="UNSUPPORTED_PLATFORM",
            reason=f"No safety grammar for platform {norm_platform!r}",
        )

    @staticmethod
    def safe_examples() -> tuple[str, ...]:
        """Minimal representative examples for Agent context disclosure."""
        return (
            "show version",
            "show ip ospf neighbor json",
            "show ip ospf interface json",
            "show ip ospf database",
            "show ip route json",
            "show interface brief",
            "show bgp summary json",
        )


DEFAULT_CLI_SAFETY_POLICY = CommandSafetyPolicy()


def cli_admission_issue(
    exc: Exception, *, requested: str | None = None,
) -> dict[str, JsonValue] | None:
    """Return only the command choices already admitted by the read-only gateway."""
    if not isinstance(exc, CliCommandDenied):
        return None
    reason = exc.reason
    if requested is not None and exc.allowed_commands:
        # Only surface a wider capture when this exact device lists the base command.
        base, pipe, _ = requested.partition("|")
        wider = next((cmd for cmd in exc.allowed_commands
                      if pipe and cmd.casefold() == base.strip().casefold()), None)
        reason = (
            f"The filtered command is unavailable on {exc.device}. The catalog lists '{wider}' "
            "without the filter. You can locate captured text with search_observations when available."
            if wider else f"Choose an exact command listed for {exc.device}."
        )
    return {
        "stage": "HOST_ADMISSION",
        "code": exc.code,
        "reason": reason,
        "device": exc.device,
        "allowed_commands": list(exc.allowed_commands),
    }
