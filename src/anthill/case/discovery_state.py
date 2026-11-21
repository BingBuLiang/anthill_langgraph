"""Durable identities and execution state for discovery."""

import json
from enum import StrEnum
from hashlib import sha256
from typing import Self

from pydantic import AwareDatetime, Field, model_validator

from anthill.case.admission import DiscoveryAdmission, reservation_key
from anthill.contracts.base import StrictModel
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope


class DiscoveryAttemptStatus(StrEnum):
    RESERVED = "RESERVED"
    RUNNING = "RUNNING"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"
    UNCERTAIN = "UNCERTAIN"

    @property
    def in_flight(self) -> bool:
        return self in (self.RESERVED, self.RUNNING)


class DiscoveryAction(StrictModel):
    action_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    request_fingerprint: str = Field(min_length=1)


def discovery_action(
    admission: DiscoveryAdmission, scope: InvestigationScope, query_key: str
) -> DiscoveryAction:
    """The same need and authorized query strategy have one identity across attempts."""
    request = admission.request
    if request is None or not admission.admitted or scope.case_id != admission.case_id:
        raise ValueError("a discovery action requires an admitted request for its Case")
    semantic_request = request.model_dump(mode="json", exclude={"request_id"})
    logical_query = (
        admission.case_id,
        admission.need_id,
        scope.scope_id,
        scope.revision,
        scope.task_contract_revision,
        query_key,
    )
    fingerprint = (*logical_query, semantic_request, admission.reserved)

    def digest(value: tuple) -> str:
        return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    return DiscoveryAction(
        action_id=f"discovery-action:{digest(logical_query)}",
        case_id=admission.case_id,
        request_fingerprint=digest(fingerprint),
    )


class DiscoveryAttemptRecord(StrictModel):
    """The Gateway's request_id is the attempt identity and the budget key is derived from it."""

    case_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    round_number: int = Field(ge=1)
    admission: DiscoveryAdmission
    status: DiscoveryAttemptStatus = DiscoveryAttemptStatus.RESERVED
    lease_token: str = Field(min_length=1)
    lease_expires_at: AwareDatetime

    @model_validator(mode="after")
    def matches_request(self) -> Self:
        request = self.admission.request
        if (
            request is None
            or not self.admission.admitted
            or request.request_id != self.attempt_id
            or request.case_id != self.case_id
            or self.admission.case_id != self.case_id
            or self.admission.operation != request.operation
            or self.admission.reservation_key != reservation_key(self.case_id, self.attempt_id)
        ):
            raise ValueError("durable attempt identity must match the admitted request")
        return self


class DiscoveryBinding(StrictModel):
    """Lab and query scope attested at Case creation, used before a resumed dispatch."""

    lab_name: str = Field(min_length=1)
    config_epoch: str | None
    query_scope: ReadScope | None
    state_epoch: str | None = None
