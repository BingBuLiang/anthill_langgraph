"""Read-only environment contract used for Case admission and replay."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import ReadRequest


@dataclass(frozen=True, slots=True)
class NetworkSnapshot:
    config_epoch: str
    state_epoch: str

    def stamp(self) -> dict[str, str]:
        return {"config_epoch": self.config_epoch, "state_epoch": self.state_epoch}


@dataclass(frozen=True, slots=True)
class DeviceDirectory:
    lab_name: str
    devices: frozenset[str]


class ConnectedNetwork(Protocol):
    @property
    def directory(self) -> DeviceDirectory: ...

    @property
    def snapshot(self) -> NetworkSnapshot | None: ...

    @property
    def inventory_source_ref(self) -> str | None: ...

    def with_raw_outputs(self, raw_outputs: RawOutputStore) -> ConnectedNetwork: ...

    def gateway(
        self,
        *,
        case_id: str,
        observations: InMemoryObservationStore,
        authorize: Callable[[ReadRequest], None],
        initiator: str | None = "host",
    ) -> GatekeepingReadGateway: ...


class DiagnosisEnvironment(Protocol):
    async def connect(self) -> ConnectedNetwork: ...
