"""Offline tests for the bounded Telnet console transport."""

from __future__ import annotations

import pytest
from gns3_fakes import NEGOTIATION, FakeConsole, unused_port

from anthill.gns3.console import DO, DONT, IAC, SB, SE, WILL, Gns3Console, TelnetFilter

VPCS_IP = "NAME        : PC1[1]\r\nIP/MASK     : 192.168.1.11/24"


def _console(**kwargs) -> Gns3Console:
    limits = {"connect_timeout": 1.0, "command_timeout": 2.0, "idle_timeout": 0.5}
    limits.update(kwargs)
    return Gns3Console(**limits)


def test_telnet_filter_answers_negotiation_and_keeps_text_bytewise() -> None:
    filt = TelnetFilter()
    stream = (
        NEGOTIATION
        + b"PC1> "
        + bytes([IAC, IAC])
        + b"x"
        + bytes([IAC, SB, 1, 2, IAC, SE])
        + b"!"
    )
    out = b""
    reply = b""
    for byte in stream:
        data, answer = filt.feed(bytes([byte]))
        out += data
        reply += answer
    assert out == b"PC1> \xffx!"
    assert reply == bytes([IAC, DO, 1, IAC, DO, 3, IAC, DONT, 0, IAC, WILL, 0])


def test_console_rejects_bad_limits() -> None:
    with pytest.raises(ValueError):
        Gns3Console(command_timeout=0)
    with pytest.raises(ValueError):
        Gns3Console(max_bytes=10)


async def test_runs_command_and_cleans_echo_output_and_prompt() -> None:
    console = await FakeConsole("PC1", {"show ip": VPCS_IP}).start()
    try:
        result = await _console().run("127.0.0.1", console.port, "PC1", "show ip")
    finally:
        await console.stop()
    assert result.error is None and result.truncated is False and result.dispatched is True
    assert result.output == "NAME        : PC1[1]\nIP/MASK     : 192.168.1.11/24"
    assert console.connections == 1
    assert console.commands == ["show ip"]
    assert console.negotiation_replies == bytes(
        [IAC, DO, 1, IAC, DO, 3, IAC, DONT, 0, IAC, WILL, 0]
    )


async def test_prompt_already_present_in_greeting_skips_newline_probe() -> None:
    greeting = NEGOTIATION + b"\r\nPC1> "
    console = await FakeConsole(
        "PC1", {"show version": "VPCS 0.8.4"}, mode="normal", greeting=greeting,
    ).start()
    try:
        result = await _console().run("127.0.0.1", console.port, "PC1", "show version")
    finally:
        await console.stop()
    assert result.error is None
    assert result.output == "VPCS 0.8.4"
    assert console.commands == ["show version"]


async def test_fragmented_response_is_reassembled() -> None:
    console = await FakeConsole("PC1", {"show ip": VPCS_IP}, mode="split").start()
    try:
        result = await _console(command_timeout=5.0, idle_timeout=1.0).run(
            "127.0.0.1", console.port, "PC1", "show ip",
        )
    finally:
        await console.stop()
    assert result.error is None
    assert result.output == "NAME        : PC1[1]\nIP/MASK     : 192.168.1.11/24"


async def test_oversized_output_is_truncated_at_limit() -> None:
    console = await FakeConsole("PC1", mode="flood").start()
    try:
        result = await _console(max_bytes=512).run("127.0.0.1", console.port, "PC1", "show ip")
    finally:
        await console.stop()
    assert result.truncated is True and result.error is None and result.dispatched is True
    assert len(result.output) <= 512
    assert result.output == "A" * len(result.output)


async def test_connection_refused_is_explicit() -> None:
    # Windows retries refused loopback connects for about two seconds.
    result = await _console(connect_timeout=5.0).run("127.0.0.1", unused_port(), "PC1", "show ip")
    assert result.error == "CONSOLE_UNREACHABLE"
    assert result.dispatched is False and result.output == ""


async def test_console_closed_before_prompt_is_explicit() -> None:
    console = await FakeConsole("PC1", mode="close").start()
    try:
        result = await _console().run("127.0.0.1", console.port, "PC1", "show ip")
    finally:
        await console.stop()
    assert result.error == "CONSOLE_CLOSED" and result.dispatched is False


async def test_console_closed_after_command_is_explicit() -> None:
    console = await FakeConsole("PC1", {"show ip": VPCS_IP}, mode="eof").start()
    try:
        result = await _console().run("127.0.0.1", console.port, "PC1", "show ip")
    finally:
        await console.stop()
    assert result.error == "CONSOLE_CLOSED" and result.dispatched is True


async def test_extra_prompt_names_accept_vpcs_default_prompt() -> None:
    console = await FakeConsole("VPCS", {"show ip": VPCS_IP}).start()
    try:
        accepted = await _console().run(
            "127.0.0.1", console.port, "GOOGLEWEBSERVER01", "show ip",
            prompt_names=("VPCS",),
        )
        rejected = await _console(command_timeout=0.4, idle_timeout=0.15).run(
            "127.0.0.1", console.port, "GOOGLEWEBSERVER01", "show ip",
        )
    finally:
        await console.stop()
    assert accepted.error is None and accepted.dispatched is True
    assert accepted.output == "NAME        : PC1[1]\nIP/MASK     : 192.168.1.11/24"
    assert rejected.error == "NO_PROMPT" and rejected.dispatched is False
    assert console.commands == ["show ip"]


async def test_console_without_prompt_never_dispatches() -> None:
    console = await FakeConsole("PC1", mode="no_prompt").start()
    try:
        result = await _console(command_timeout=0.4, idle_timeout=0.15).run(
            "127.0.0.1", console.port, "PC1", "show ip",
        )
    finally:
        await console.stop()
    assert result.error == "NO_PROMPT" and result.dispatched is False
    assert console.commands == []


@pytest.mark.parametrize(
    ("command_timeout", "idle_timeout", "expected"),
    [
        (0.25, 0.1, "IDLE_TIMEOUT"),
        (0.5, 0.5, "TIMEOUT"),
    ],
)
async def test_silent_command_reports_timeout_class(
    command_timeout: float, idle_timeout: float, expected: str,
) -> None:
    console = await FakeConsole("PC1", mode="silent_command").start()
    try:
        result = await _console(
            command_timeout=command_timeout, idle_timeout=idle_timeout,
        ).run("127.0.0.1", console.port, "PC1", "show ip")
    finally:
        await console.stop()
    assert result.error == expected
    assert result.dispatched is True
    assert console.commands == ["show ip"]
