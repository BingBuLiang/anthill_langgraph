from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import Ref, StrictModel
from anthill.host.resources import BudgetResource
from anthill.host.scopes import InvestigationScope

CliCaptureAccess = Literal["ARCHIVE", "ACQUIRE_AND_ARCHIVE"]


class ResourceQuota(StrictModel):
    resource: BudgetResource
    limit: int | None = Field(strict=True, ge=0)


class LocalBudgetGrant(StrictModel):
    """Display of Host-reserved local quotas; BudgetLedger is authoritative."""

    lease_ref: Ref
    quotas: tuple[ResourceQuota, ...]
    wall_time_seconds: int = Field(strict=True, gt=0)
    deadline_at: AwareDatetime

    @model_validator(mode="after")
    def unique_resources(self) -> "LocalBudgetGrant":
        keys = [q.resource for q in self.quotas]
        if len(keys) != len(set(keys)):
            raise ValueError("budget resource must not appear twice")
        return self


class VerificationAssignment(StrictModel):
    """Host 签发的请求执行记录。执行时仍须核实授权、精确范围、租约和预算。"""

    assignment_ref: Ref

    # 验证目标
    request_ref: Ref
    diagnosis_revision: int = Field(strict=True, ge=0)

    # Host 批准的实际调查范围
    granted_scope: InvestigationScope

    # Host 批准的只读调查操作
    observation_operations: frozenset[Ref] = frozenset()
    # Whole device capture authority for the exact command, separate from goal selectors.
    cli_capture_commands: dict[Ref, dict[Ref, CliCaptureAccess]] = Field(default_factory=dict)
    normalized_config_devices: frozenset[Ref] = frozenset()

    # Host 授权记录
    authorization_ref: Ref

    # 本次委派的局部预算
    budget: LocalBudgetGrant

    # 委派有效期
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def verify_local_consistency(self) -> "VerificationAssignment":

        if not self.cli_capture_commands.keys() <= self.granted_scope.devices:
            raise ValueError("CLI capture devices must belong to the assignment")
        if self.cli_capture_commands and "READ_CLI" not in self.observation_operations:
            raise ValueError("CLI capture grants require READ_CLI observation authority")
        if not self.normalized_config_devices <= self.granted_scope.devices:
            raise ValueError("normalized config devices must belong to the assignment")


        if self.issued_at >= self.expires_at:
            raise ValueError("assignment expiration must follow issuance")

        if self.budget.deadline_at > self.expires_at:
            raise ValueError("budget deadline cannot exceed assignment expiration")

        if self.budget.deadline_at <= self.issued_at:
            raise ValueError("budget deadline must follow issuance")

        if not self.granted_scope.targets:
            raise ValueError("empty granted scope")

        return self
