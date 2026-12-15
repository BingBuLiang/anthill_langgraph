"""Read-only environment contract used for Case admission and replay."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from anthill.case.records import CaseRecord
from anthill.evidence.observations import InMemoryObservationStore
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.raw_outputs import RawOutputStore


@dataclass(frozen=True, slots=True)
class NetworkSnapshot:
    config_epoch: str
    state_epoch: str

    def stamp(self) -> dict[str, str]:
        return {"config_epoch": self.config_epoch, "state_epoch": self.state_epoch}


class DiagnosisTopology(Protocol):
    @property
    def lab_name(self) -> str: ...

    @property
    def devices(self) -> frozenset[str]: ...

    @property
    def device_capabilities(self) -> Mapping[str, Mapping[str, str]]: ...


class ConnectedNetwork(Protocol):
    @property
    def topology(self) -> DiagnosisTopology: ...

    @property
    def snapshot(self) -> NetworkSnapshot | None: ...

    @property
    def inventory_source_ref(self) -> str | None: ...

    def with_raw_outputs(self, raw_outputs: RawOutputStore) -> ConnectedNetwork: ...

    def gateway(
        self,
        *,
        case: CaseRecord,
        capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore,
        permissions: ReadPermissionPolicy,
        initiator: str | None = "host",
    ) -> GatekeepingReadGateway: ...


class DiagnosisEnvironment(Protocol):
    async def connect(self) -> ConnectedNetwork: ...
