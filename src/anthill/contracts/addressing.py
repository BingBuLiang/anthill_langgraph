"""Shared IP address and prefix types for network contracts."""

from typing import Annotated

from pydantic import BeforeValidator, IPvAnyNetwork


def _require_cidr(value: object) -> str:
    """Require an IP network string with an explicit CIDR prefix length."""
    if isinstance(value, str):
        _, separator, length = value.partition("/")
        if separator and length.isascii() and length.isdecimal():
            return value
    raise ValueError("prefix must be a CIDR string")


type RoutePrefix = Annotated[IPvAnyNetwork, BeforeValidator(_require_cidr)]
