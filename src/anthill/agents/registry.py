"""Validated role blueprints loaded from trusted deployment resources."""

import re
import tomllib
from collections.abc import Iterable
from dataclasses import replace
from importlib.resources import files
from importlib.resources.abc import Traversable
from types import MappingProxyType
from typing import Self

from anthill.agents.models import AgentBlueprint, InvalidRoleConfiguration

_REQUIRED_KEYS = {
    "id",
    "version",
    "name",
    "description",
    "model",
    "capabilities",
    "tool_tags",
    "max_turns",
    "max_seconds",
    "prompt_file",
}


class AgentRoleRegistry:
    def __init__(self, definitions: Iterable[AgentBlueprint]) -> None:
        roles: dict[str, AgentBlueprint] = {}
        for definition in definitions:
            role_id = definition.definition_id
            if role_id in roles:
                raise InvalidRoleConfiguration(f"Duplicate role ID {role_id!r}")
            roles[role_id] = definition
        if not roles:
            raise InvalidRoleConfiguration("No agent roles configured")
        self._roles = MappingProxyType(roles)

    @classmethod
    def from_package(cls, *, subdirectory: str | None = None) -> Self:
        """Load the top-level definitions or one explicitly selected subdirectory."""
        directory = files("anthill.agents").joinpath("definitions")
        if subdirectory is not None:
            if not re.fullmatch(r"[\w-]+", subdirectory):
                raise InvalidRoleConfiguration("subdirectory must be a single directory name")
            directory = directory.joinpath(subdirectory)
        return cls.from_directory(directory)

    @classmethod
    def from_directory(cls, directory: Traversable) -> Self:
        try:
            configs = sorted(
                (
                    path
                    for path in directory.iterdir()
                    if path.name.endswith(".toml") and path.is_file()
                ),
                key=lambda path: path.name,
            )
        except OSError as exc:
            raise InvalidRoleConfiguration(f"Cannot read role directory {directory}") from exc
        return cls(_load_definition(directory, path) for path in configs)

    def ids(self) -> tuple[str, ...]:
        return tuple(self._roles)

    def get(self, role_id: str) -> AgentBlueprint:
        try:
            return self._roles[role_id]
        except KeyError as exc:
            raise InvalidRoleConfiguration(f"Unknown agent role {role_id!r}") from exc

    def blueprint(self, role_id: str, *, model: str | None = None) -> AgentBlueprint:
        definition = self.get(role_id)
        return definition if model is None else replace(definition, model=model)


def _load_definition(directory: Traversable, path: Traversable) -> AgentBlueprint:
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        missing = _REQUIRED_KEYS - config.keys()
        unknown = config.keys() - _REQUIRED_KEYS - {
            "handoff_timeout_seconds", "initial_limits", "delegated_limits",
        }
        if missing or unknown:
            raise InvalidRoleConfiguration(
                f"Missing fields {sorted(missing)}, unknown fields {sorted(unknown)}"
            )
        prompt_file = config["prompt_file"]
        if not isinstance(prompt_file, str) or not re.fullmatch(r"[\w.-]+\.md", prompt_file):
            raise InvalidRoleConfiguration("prompt_file must name a sibling Markdown file")

        tags = {}
        for field in ("capabilities", "tool_tags"):
            if not isinstance(config[field], list):
                raise InvalidRoleConfiguration(f"{field} must be a list")
            tags[field] = tuple(config[field])

        return AgentBlueprint(
            definition_id=config["id"],
            definition_version=config["version"],
            name=config["name"],
            instructions=directory.joinpath(prompt_file).read_text(encoding="utf-8"),
            model=config["model"],
            description=config["description"],
            capabilities=tags["capabilities"],
            tool_tags=tags["tool_tags"],
            max_turns=config["max_turns"],
            max_seconds=config["max_seconds"],
            handoff_timeout_seconds=config.get("handoff_timeout_seconds"),
            initial_limits=config.get("initial_limits", {}),
            delegated_limits=config.get("delegated_limits", {}),
        )
    except (OSError, ValueError) as exc:
        raise InvalidRoleConfiguration(f"Invalid role definition {path.name}: {exc}") from exc
