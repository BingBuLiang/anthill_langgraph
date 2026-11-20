"""Host-managed investigation scopes; these records are NOT authorization tokens."""

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel


class InvestigationTarget(StrictModel):
    """A concrete intended network location; None means UNSPECIFIED, not ANY."""

    device: str = Field(min_length=1)
    vrf: str | None = None
    afi_safi: str | None = None
    stage: str | None = None  # e.g. bgp_import, bgp_export
    table: str | None = None  # e.g. adj_rib_in_pre_policy
    peer: str | None = None
    prefix: str | None = None
    path_ref: str | None = None
    policy_name: str | None = Field(default=None, min_length=1)

    def matches_exactly(self, target: "InvestigationTarget") -> bool:
        """Match each selector dimension. An unspecified dimension matches only itself."""
        return all(
            getattr(self, field) == getattr(target, field)
            for field in InvestigationTarget.model_fields
        )


class InvestigationScope(StrictModel):
    """Versioned, bounded investigation footprint, stored by the Host."""

    scope_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    revision: int = Field(strict=True, ge=0)
    targets: tuple[InvestigationTarget, ...] = Field(min_length=1)
    path_refs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_targets(self) -> "InvestigationScope":
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("duplicate investigation targets")
        if any(not ref for ref in self.path_refs) or len(set(self.path_refs)) != len(
            self.path_refs
        ):
            raise ValueError("path_refs must be unique nonempty refs")
        for target in self.targets:
            if target.path_ref is not None and target.path_ref not in self.path_refs:
                raise ValueError("target.path_ref must be declared in scope.path_refs")
        return self

    def contains_exact_target(self, target: InvestigationTarget) -> bool:
        return any(granted.matches_exactly(target) for granted in self.targets)

    @property
    def devices(self) -> frozenset[str]:
        return frozenset(target.device for target in self.targets)


class ScopeExpansionRequest(StrictModel):
    """Agent request for new investigation objects; Host must decide and reissue a scope."""

    request_id: str = Field(min_length=1)
    goal_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    current_scope_ref: str = Field(min_length=1)
    proposed_targets: tuple[InvestigationTarget, ...] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    supporting_evidence_refs: tuple[str, ...] = ()
