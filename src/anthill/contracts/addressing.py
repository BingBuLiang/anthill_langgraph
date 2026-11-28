"""网络契约层共享的 IP 地址与路由前缀类型定义（L1-L3 通用）。"""

from ipaddress import IPv4Network, IPv6Network
from typing import Annotated

from pydantic import BeforeValidator, IPvAnyNetwork
from pydantic_core import PydanticCustomError


def _require_cidr(value: object) -> object:
    r"""强制校验路由前缀必须包含显式 CIDR 斜杠前缀长度，或已为网络实例。

    **契约设计意图与不变量**

    标准 Python `ipaddress.ip_network("192.0.2.0")` 会将不带斜杠的 IP 字符串
    静默推导为 `/32` 主机路由。
    在网络诊断与 BGP/路由表契约中，这种隐式推导极易导致将未明确掩码的网络前缀错误地当成主机路由，
    从而破坏命题身份与覆盖域的精确性。
    因此本校验器强制要求：
    1. 若为字符串输入，必须包含 `/` 分隔符且后接十进制前缀长度（例如 `"192.0.2.0/24"`）；
    2. 若已为 `IPv4Network` 或 `IPv6Network` 实例，直接放行通过；
    3. 主机位未清零（如 `"192.0.2.1/24"`）等情况由底层 `IPvAnyNetwork` 进一步严格校验。

    Args:
        value: 待检验的前缀输入值。

    Returns:
        通过预检的字符串或网络对象。

    Raises:
        PydanticCustomError: 当字符串未包含显式 CIDR 斜杠或长度非合法十进制时。
    """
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
r"""严格要求显式 CIDR 斜杠表示法的类型化 IP 路由前缀类型。

无论在 L2 只读能力（`BgpRouteScope`）还是在 L3 对象身份（`BgpRouteIdentity`）中，
均统一采用该类型，保证前后端在网络前缀校验语义与反序列化行为上完全一致。
"""
