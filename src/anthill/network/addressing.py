from ipaddress import IPv4Network, IPv6Network
from typing import Annotated

from pydantic import BeforeValidator, IPvAnyNetwork
from pydantic_core import PydanticCustomError


def _require_cidr(value: object) -> object:
    """强制校验路由前缀必须包含显式 CIDR 斜杠前缀长度，或已为网络实例。"""
    if isinstance(value, (IPv4Network, IPv6Network)):
        return value
    if isinstance(value, str):
        _, separator, length = value.partition("/")
        if separator and length.isascii() and length.isdecimal():
            return value
    raise PydanticCustomError(
        "addressing_invalid_cidr",
        "Supply a CIDR prefix string with '/' and prefix length (e.g. '10.10.10.0/24').",
    )


type RoutePrefix = Annotated[IPvAnyNetwork, BeforeValidator(_require_cidr)]
