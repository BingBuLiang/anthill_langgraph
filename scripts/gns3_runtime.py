"""Shared .env parsing and read-only transport builders for live GNS3 scripts."""

from __future__ import annotations

import math
import os
from pathlib import Path

from anthill.gns3 import Gns3Client, Gns3Console, Gns3Environment

DEFAULT_PROJECT = "tests"
DEFAULT_HTTP_TIMEOUT = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_COMMAND_TIMEOUT = 10.0
DEFAULT_IDLE_TIMEOUT = 2.0
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024


def load_dotenv(path: Path) -> dict[str, str | None]:
    values: dict[str, str | None] = {}
    if path.is_file():
        from dotenv import dotenv_values

        values = dict(dotenv_values(path))
    # Process environment variables always win over values written in the file.
    return {**values, **os.environ}


def positive_number(config: dict[str, str | None], key: str, default: float) -> float:
    raw = (config.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be a positive number.") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{key} must be a positive number.")
    return value


def positive_integer(config: dict[str, str | None], key: str, default: int) -> int:
    raw = (config.get(key) or "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) < 256:
        raise ValueError(f"{key} must be an integer of at least 256.")
    return int(raw)


def build_console(config: dict[str, str | None]) -> Gns3Console:
    return Gns3Console(
        connect_timeout=positive_number(
            config, "ANTHILL_GNS3_CONSOLE_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT,
        ),
        command_timeout=positive_number(
            config, "ANTHILL_GNS3_CONSOLE_COMMAND_TIMEOUT", DEFAULT_COMMAND_TIMEOUT,
        ),
        idle_timeout=positive_number(
            config, "ANTHILL_GNS3_CONSOLE_IDLE_TIMEOUT", DEFAULT_IDLE_TIMEOUT,
        ),
        max_bytes=positive_integer(
            config, "ANTHILL_GNS3_MAX_OUTPUT_BYTES", DEFAULT_MAX_OUTPUT_BYTES,
        ),
    )


def build_environment(config: dict[str, str | None], project: str) -> Gns3Environment:
    host = (config.get("GNS3_HOST") or "").strip()
    port = (config.get("GNS3_PORT") or "").strip() or "3080"
    username = config.get("GNS3_USERNAME") or ""
    password = config.get("GNS3_PASSWORD") or ""
    if not host:
        raise ValueError("GNS3_HOST is required.")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError("GNS3_PORT must be a TCP port number.")
    if not username or not password:
        raise ValueError("GNS3_USERNAME and GNS3_PASSWORD are required.")
    client = Gns3Client(
        f"http://{host}:{int(port)}",
        username=username,
        password=password,
        timeout=positive_number(config, "ANTHILL_GNS3_HTTP_TIMEOUT", DEFAULT_HTTP_TIMEOUT),
        max_response_bytes=positive_integer(
            config, "ANTHILL_GNS3_MAX_RESPONSE_BYTES", DEFAULT_MAX_RESPONSE_BYTES,
        ),
    )
    return Gns3Environment(client=client, project=project, console=build_console(config))
