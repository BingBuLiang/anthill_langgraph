"""Minimal Telnet-over-TCP console transport for GNS3 node consoles.

Python 3.13 removed ``telnetlib``; this module keeps only the negotiation needed
to talk to a GNS3 telnet console and bounds every read.
"""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
_ECHO, _SGA, _BINARY = 1, 3, 0

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_COMMAND_TIMEOUT = 10.0
DEFAULT_IDLE_TIMEOUT = 2.0
DEFAULT_MAX_BYTES = 1024 * 1024
_HANDSHAKE_IDLE = 0.3


@dataclass(frozen=True, slots=True)
class ConsoleResult:
    """Cleaned CLI output and an explicit transport outcome, never an inference."""

    output: str
    error: str | None = None
    truncated: bool = False
    dispatched: bool = False


class TelnetFilter:
    """Strip Telnet commands from the byte stream and answer them conservatively."""

    def __init__(self) -> None:
        self._state = "data"
        self._verb = 0

    def feed(self, data: bytes) -> tuple[bytes, bytes]:
        out = bytearray()
        reply = bytearray()
        for byte in data:
            if self._state == "data":
                if byte == IAC:
                    self._state = "iac"
                else:
                    out.append(byte)
            elif self._state == "iac":
                if byte == IAC:
                    out.append(byte)
                    self._state = "data"
                elif byte in (WILL, WONT, DO, DONT):
                    self._verb, self._state = byte, "option"
                elif byte == SB:
                    self._state = "sub"
                else:
                    self._state = "data"
            elif self._state == "option":
                reply.extend(self._answer(self._verb, byte))
                self._state = "data"
            elif self._state == "sub":
                if byte == IAC:
                    self._state = "sub_iac"
            elif self._state == "sub_iac":
                self._state = "data" if byte == SE else "sub"
        return bytes(out), bytes(reply)

    @staticmethod
    def _answer(verb: int, option: int) -> bytes:
        if verb == WILL:
            return bytes([IAC, DO if option in (_ECHO, _SGA) else DONT, option])
        if verb == DO:
            return bytes([IAC, WILL if option == _BINARY else WONT, option])
        return b""


def _prompt_pattern(names: str | tuple[str, ...]) -> re.Pattern[str]:
    candidates = (names,) if isinstance(names, str) else names
    if not candidates:
        raise ValueError("At least one console prompt name is required")
    alternatives = "|".join(re.escape(item) + ">" for item in candidates)
    return re.compile(r"(?:^|\n)[ \t]*(" + alternatives + r")[ \t]*\Z", re.IGNORECASE)


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _clean_output(text: str, command: str, pattern: re.Pattern[str]) -> str:
    matches = list(pattern.finditer(text))
    body = text[: matches[-1].start()] if matches else text
    lines = body.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines:
        first = lines[0].strip()
        if first == command or re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,64}> " + re.escape(command), first, re.IGNORECASE
        ):
            lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


class Gns3Console:
    """Open a short-lived connection per read and return bounded cleaned output."""

    def __init__(
        self,
        *,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        limits = (connect_timeout, command_timeout, idle_timeout)
        if any(not math.isfinite(value) or value <= 0 for value in limits):
            raise ValueError("Invalid GNS3 console timeouts")
        if type(max_bytes) is not int or max_bytes < 256:
            raise ValueError("Invalid GNS3 console output limit")
        self.connect_timeout = connect_timeout
        self.command_timeout = command_timeout
        self.idle_timeout = idle_timeout
        self.max_bytes = max_bytes

    async def run(
        self,
        host: str,
        port: int,
        name: str,
        command: str,
        *,
        prompt_names: tuple[str, ...] = (),
    ) -> ConsoleResult:
        """Run one admitted command on ``name``'s console and always close the socket.

        ``prompt_names`` lists extra console prompts accepted for this device,
        such as VPCS's default ``VPCS>`` for node names beyond its 12-character
        hostname limit.
        """
        loop = asyncio.get_running_loop()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=self.connect_timeout
            )
        except TimeoutError:
            return ConsoleResult("", error="TIMEOUT")
        except OSError:
            return ConsoleResult("", error="CONSOLE_UNREACHABLE")
        filt = TelnetFilter()
        pattern = _prompt_pattern((name, *prompt_names))
        deadline = loop.time() + self.command_timeout
        try:
            kind = await self._handshake(reader, writer, filt, pattern, deadline)
            if kind != "ready":
                return ConsoleResult("", error=kind)
            try:
                writer.write((command + "\r\n").encode("ascii"))
                await writer.drain()
            except OSError:
                return ConsoleResult("", error="CONSOLE_CLOSED")
            response = bytearray()
            kind = await self._exchange(
                reader, writer, filt, response,
                deadline=deadline, idle=self.idle_timeout, pattern=pattern,
            )
            output = _clean_output(_decode(bytes(response)), command, pattern)
            if kind == "prompt":
                return ConsoleResult(output, dispatched=True)
            if kind == "limit":
                return ConsoleResult(output, truncated=True, dispatched=True)
            error = {
                "eof": "CONSOLE_CLOSED",
                "timeout": "TIMEOUT",
                "idle": "IDLE_TIMEOUT",
            }.get(kind, "CONSOLE_CLOSED")
            return ConsoleResult(output, error=error, dispatched=True)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, TimeoutError):
                pass

    async def _handshake(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        filt: TelnetFilter,
        pattern: re.Pattern[str],
        deadline: float,
    ) -> str:
        """Wait for the console prompt; some consoles (VPCS) need a newline first."""
        loop = asyncio.get_running_loop()
        idle = min(self.idle_timeout, _HANDSHAKE_IDLE)
        kind = await self._exchange(
            reader, writer, filt, bytearray(),
            deadline=min(deadline, loop.time() + idle), idle=idle, pattern=pattern,
        )
        if kind == "prompt":
            return "ready"
        if kind == "eof":
            return "CONSOLE_CLOSED"
        if kind == "limit":
            return "NO_PROMPT"
        try:
            writer.write(b"\r\n")
            await writer.drain()
        except OSError:
            return "CONSOLE_CLOSED"
        kind = await self._exchange(
            reader, writer, filt, bytearray(),
            deadline=deadline, idle=idle, pattern=pattern,
        )
        if kind == "prompt":
            return "ready"
        if kind in {"idle", "timeout"}:
            return "NO_PROMPT"
        return "CONSOLE_CLOSED"

    async def _exchange(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        filt: TelnetFilter,
        buffer: bytearray,
        *,
        deadline: float,
        idle: float,
        pattern: re.Pattern[str],
    ) -> str:
        """Read until the prompt appears at the end of the stream or a bound is hit.

        Returns ``prompt``, ``limit``, ``eof``, ``timeout`` or ``idle``.
        """
        loop = asyncio.get_running_loop()
        while True:
            if pattern.search(_decode(bytes(buffer))):
                return "prompt"
            if len(buffer) >= self.max_bytes:
                return "limit"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout"
            try:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=min(remaining, idle))
            except TimeoutError:
                return "timeout" if deadline - loop.time() <= 0 else "idle"
            except OSError:
                return "eof"
            if not chunk:
                return "eof"
            data, reply = filt.feed(chunk)
            if reply:
                try:
                    writer.write(reply)
                    await writer.drain()
                except OSError:
                    return "eof"
            room = self.max_bytes - len(buffer)
            if len(data) > room:
                buffer.extend(data[:room])
                return "limit"
            buffer.extend(data)
