"""Network gateway adapters."""

from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.adapters.fake import FakeReadGateway

__all__ = ["ContainerlabReadGateway", "FakeReadGateway"]
