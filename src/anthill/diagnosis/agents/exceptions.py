"""Errors raised while loading agent roles or building their backend."""

from anthill.contracts.errors import DomainError


class InvalidRoleConfiguration(DomainError, ValueError):
    """An agent role is missing, duplicated, or invalid."""


class AgentBackendUnavailable(DomainError):
    """The requested agent SDK could not be imported."""


class ModelCallFailed(DomainError, ValueError):
    """A bounded model request failed or produced an invalid proposal."""
