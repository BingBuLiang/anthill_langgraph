from __future__ import annotations

from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel


class AttestedInventory(StrictModel):
    source_ref: str = Field(min_length=1)
    lab_name: str = Field(min_length=1)
    config_epoch: str | None = Field(default=None, min_length=1)
    devices: frozenset[str] = Field(min_length=1)

    @model_validator(mode="after")
    def canonical_device_names(self) -> Self:
        r"""设备名必须非空且已经大写；不做静默改名。"""
        if any(not device.strip() for device in self.devices):
            raise ValueError("an attested inventory needs non-blank device names")
        wrong_case = sorted(device for device in self.devices if device != device.upper())
        if wrong_case:
            raise ValueError(
                "attested inventory device names must be upper case: " + ", ".join(wrong_case)
            )
        return self


def attested_inventory(
    *,
    lab_name: str,
    devices: frozenset[str] | set[str] | tuple[str, ...],
    source_ref: str | None = None,
    config_epoch: str | None = None,
) -> AttestedInventory:
    return AttestedInventory(
        source_ref=source_ref or f"inventory:network:{lab_name}",
        lab_name=lab_name,
        config_epoch=config_epoch,
        devices=frozenset(device.strip().upper() for device in devices),
    )
