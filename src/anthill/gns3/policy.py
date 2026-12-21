"""Reviewed read-only CLI safety policies for nodes attached through GNS3.

Platforms are attested from GNS3 node metadata; a device without a reviewed
policy is never exposed for reading.
"""

from __future__ import annotations

from typing import Protocol

from anthill.network.cli_policy import CliAdmissionDecision

VPCS_PLATFORM = "vpcs"
VPCS_CLI_POLICY_VERSION = "vpcs-cli-safety-v1"
GNS3_CLI_POLICY_VERSION = "gns3-dispatch-v1"

_MAX_COMMAND_CHARS = 256
_FORBIDDEN_CHARS = frozenset(";|&><`$(){}\\\'\"*?~!#")
_VPCS_WRITE_OR_MODE_HEADS = frozenset({
    "ip", "ipv6", "ipconfig", "set", "clear", "save", "load", "relay", "rlogin",
    "dhcp", "ping", "trace", "traceroute", "sleep", "echo", "quit", "exit",
    "disconnect",
})
_VPCS_SENSITIVE_SHOW_TARGETS = frozenset({"history"})
# Exact, unabbreviated VPCS 0.8.x read-only families. `show dump`/`show echo`
# only report console flags and are deliberately excluded.
_VPCS_SHOW_FAMILIES: dict[tuple[str, ...], str] = {
    ("show",): "vpcs_summary",
    ("show", "ip"): "vpcs_ip",
    ("show", "ip", "all"): "vpcs_ip_all",
    ("show", "ipv6"): "vpcs_ipv6",
    ("show", "ipv6", "all"): "vpcs_ipv6_all",
    ("show", "arp"): "vpcs_arp",
    ("show", "version"): "vpcs_version",
}
VPCS_COMMAND_EXAMPLES: tuple[str, ...] = (
    "show ip",
    "show ip all",
    "show ipv6",
    "show ipv6 all",
    "show arp",
    "show version",
)


class CommandSafetyPolicy(Protocol):
    def admit(
        self, *, platform: str | None, command: str, device: str | None = None,
    ) -> CliAdmissionDecision: ...


class VpcsReadPolicy:
    """Only reviewed VPCS `show` commands are eligible for this platform."""

    policy_version = VPCS_CLI_POLICY_VERSION

    def admit(
        self, *, platform: str | None, command: str, device: str | None = None,
    ) -> CliAdmissionDecision:
        if not isinstance(command, str):
            return self._deny(command, platform, "INVALID_COMMAND", "Command must be a string")
        raw = command.strip()
        if not raw:
            return self._deny(command, platform, "EMPTY_COMMAND", "Command must not be empty")
        if len(raw) > _MAX_COMMAND_CHARS:
            return self._deny(
                command, platform, "COMMAND_TOO_LONG",
                f"Command exceeds {_MAX_COMMAND_CHARS} characters",
            )
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ord(ch) > 0x7E for ch in command):
            return self._deny(
                command, platform, "UNSAFE_SYNTAX",
                "Control, newline, tab, or non-ASCII characters are forbidden",
            )
        if any(ch in _FORBIDDEN_CHARS for ch in command):
            return self._deny(
                command, platform, "UNSAFE_SYNTAX",
                "Shell metacharacters, pipes, redirects, and chaining are forbidden",
            )

        tokens = raw.split(" ")
        if any(not token for token in tokens):
            tokens = [token for token in tokens if token]
        normalized = " ".join(tokens)

        head = tokens[0].lower()
        if head in _VPCS_WRITE_OR_MODE_HEADS:
            return self._deny(
                command, platform, "MODE_SWITCH_OR_WRITE_DENIED",
                f"Command head {tokens[0]!r} is not an allowed read-only command",
            )
        if tokens[0] != "show":
            return self._deny(
                command, platform, "COMMAND_FAMILY_DENIED",
                "Only reviewed full 'show ...' read-only commands are permitted",
            )
        if len(tokens) >= 2 and tokens[1].lower() in _VPCS_SENSITIVE_SHOW_TARGETS:
            return self._deny(
                command, platform, "SENSITIVE_COMMAND_DENIED",
                f"Sensitive or unbounded show target {tokens[1]!r} is denied",
            )

        norm_platform = platform.lower() if isinstance(platform, str) and platform else None
        if norm_platform != VPCS_PLATFORM:
            return self._deny(
                command, platform, "UNSUPPORTED_PLATFORM",
                f"Platform {platform!r} is not supported for read_cli",
            )

        family = _VPCS_SHOW_FAMILIES.get(tuple(tokens))
        if family is None:
            return self._deny(
                command, platform, "COMMAND_FAMILY_DENIED",
                f"Command {normalized!r} is outside reviewed VPCS read-only families",
                norm_platform=norm_platform,
            )
        return CliAdmissionDecision(
            admitted=True,
            platform=norm_platform,
            policy_version=self.policy_version,
            requested_command=command,
            normalized_command=normalized,
            output_format="text",
            command_family=family,
            reason_code="ADMITTED",
            reason="Command admitted by VPCS read-only safety policy",
        )

    def _deny(
        self,
        command: object,
        platform: str | None,
        reason_code: str,
        reason: str,
        *,
        norm_platform: str | None = None,
    ) -> CliAdmissionDecision:
        return CliAdmissionDecision(
            admitted=False,
            platform=norm_platform if norm_platform is not None else platform,
            policy_version=self.policy_version,
            requested_command=command if isinstance(command, str) else str(command),
            reason_code=reason_code,
            reason=reason,
        )


VPCS_READ_POLICY = VpcsReadPolicy()


class Gns3ReadPolicy:
    """Dispatch each attested platform to its own reviewed read-only policy."""

    policy_version = GNS3_CLI_POLICY_VERSION

    def __init__(self, platform_policies: dict[str, CommandSafetyPolicy] | None = None) -> None:
        self._policies: dict[str, CommandSafetyPolicy] = {
            VPCS_PLATFORM: VPCS_READ_POLICY,
            **(platform_policies or {}),
        }

    def platforms(self) -> tuple[str, ...]:
        return tuple(sorted(self._policies))

    def commands_for(self, platform: str | None) -> tuple[str, ...]:
        """Commands to advertise to agents for an attested platform, if enumerated."""
        if isinstance(platform, str) and platform.lower() == VPCS_PLATFORM:
            return VPCS_COMMAND_EXAMPLES
        return ()

    def admit(
        self, *, platform: str | None, command: str, device: str | None = None,
    ) -> CliAdmissionDecision:
        norm = platform.lower() if isinstance(platform, str) and platform else None
        inner = self._policies.get(norm) if norm else None
        if inner is None:
            return CliAdmissionDecision(
                admitted=False,
                platform=platform,
                policy_version=self.policy_version,
                requested_command=command if isinstance(command, str) else str(command),
                reason_code="UNSUPPORTED_PLATFORM",
                reason=f"Platform {platform!r} is not supported for read_cli",
            )
        return inner.admit(platform=platform, command=command, device=device)


GNS3_READ_POLICY = Gns3ReadPolicy()
