"""Fail-closed YAML capability profiles; configuration never executes semantics.

Profiles declare what an installed semantic evaluator and trusted normalizer are
allowed to claim. Profile approval must be backed by external conformance tests;
adding a version to YAML cannot itself prove semantic equivalence.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, field_validator, model_validator

from anthill.contracts.base import StrictModel


class _NoDuplicateSafeLoader(yaml.SafeLoader):
    """PyYAML safe loader with duplicate keys rejected, not overwritten."""


def _unique_mapping(loader, node):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, str) or key in result:
            raise ValueError("YAML mapping keys must be unique strings")
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_NoDuplicateSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
)


class ProfileScope(StrictModel):
    predicates: tuple[str, ...] = Field(min_length=1)
    afi_safi: tuple[str, ...] = Field(min_length=1)
    stages: tuple[str, ...] = Field(min_length=1)


class ParserCompatibility(StrictModel):
    # The EvidenceRecord has a parser_version, not a parser_id. The normalizer
    # identity is therefore additionally attested by the snapshot below.
    parser_versions: tuple[str, ...] = Field(min_length=1)
    normalizer_id: str = Field(min_length=1)
    normalizer_versions: tuple[str, ...] = Field(min_length=1)


class SemanticImplementation(StrictModel):
    model_version: str = Field(min_length=1)
    evaluator_id: str = Field(min_length=1)
    ir_schema: str = Field(min_length=1)
    supported_features: frozenset[str] = Field(min_length=1)
    default_action: Literal["DENY"]


class SemanticsProfile(StrictModel):
    """Immutable *logical* profile; hash is derived from canonical content.

    A zero-length platform_versions list is deliberately a disabled profile.
    Only exact platform versions are accepted; wildcard matching fails closed.
    """

    schema_version: Literal[1]
    profile_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    platform: str = Field(min_length=1)
    platform_versions: tuple[str, ...]  # [] means no approved version yet
    scope: ProfileScope
    parser: ParserCompatibility
    implementation: SemanticImplementation

    @field_validator("platform_versions", "profile_id", "revision", "platform")
    @classmethod
    def no_wildcards(cls, value):
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if (
                not isinstance(item, str)
                or not item.strip()
                or any(x in item for x in ("*", "?", "<", ">", "^", "~"))
            ):
                raise ValueError(
                    "exact non-empty identifiers/versions required; no ranges or globs"
                )
        if isinstance(value, (list, tuple)) and len(set(value)) != len(value):
            raise ValueError("duplicate version")
        return value

    @model_validator(mode="after")
    def no_duplicate_capabilities(self) -> SemanticsProfile:
        for items in (
            self.scope.predicates,
            self.scope.afi_safi,
            self.scope.stages,
            self.parser.parser_versions,
            self.parser.normalizer_versions,
        ):
            if len(items) != len(set(items)) or any(not x for x in items):
                raise ValueError("duplicate or empty capability values")
        return self

    @property
    def digest(self) -> str:
        # Hash the complete *canonical parsed* profile, not YAML whitespace.
        canonical = self.model_dump(mode="json")
        # Capabilities are sets, and allowlists are unordered. Canonicalize
        # all of them so profile identity is stable across processes/PYTHONHASHSEED.
        canonical["platform_versions"] = sorted(canonical["platform_versions"])
        for name in ("predicates", "afi_safi", "stages"):
            canonical["scope"][name] = sorted(canonical["scope"][name])
        for name in ("parser_versions", "normalizer_versions"):
            canonical["parser"][name] = sorted(canonical["parser"][name])
        canonical["implementation"]["supported_features"] = sorted(
            self.implementation.supported_features
        )
        payload = json.dumps(
            canonical,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def from_yaml(cls, path: str | Path) -> SemanticsProfile:
        path = Path(path)
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("SemanticsProfile YAML exceeds size limit")
        with path.open("r", encoding="utf-8") as fh:
            document = yaml.load(fh, Loader=_NoDuplicateSafeLoader)
        if not isinstance(document, dict):
            raise ValueError("SemanticsProfile YAML must be a mapping")
        return cls.model_validate(document)


@dataclass(frozen=True, slots=True)
class SemanticModelDescriptor:
    """Trusted code-side contract for one installed evaluator (NOT from YAML)."""

    model_version: str
    evaluator_id: str
    ir_schema: str
    supported_features: frozenset[str]
    default_action: str
    predicates: frozenset[str]
    afi_safi: frozenset[str]
    stages: frozenset[str]

    def accepts(self, profile: SemanticsProfile) -> bool:
        spec = profile.implementation
        return (
            spec.model_version == self.model_version
            and spec.evaluator_id == self.evaluator_id
            and spec.ir_schema == self.ir_schema
            and spec.supported_features == self.supported_features
            and spec.default_action == self.default_action
            and set(profile.scope.predicates) == self.predicates
            and set(profile.scope.afi_safi) == self.afi_safi
            and set(profile.scope.stages) == self.stages
        )


@dataclass(frozen=True, slots=True)
class ProfileResolution:
    profile: SemanticsProfile | None
    reason_code: str | None = None
    detail: str | None = None


class SemanticsProfileRegistry:
    """No fallback on conflict, unsupported versions, or digest mismatch.

    **能力状态（T01/T11 标注）：已实现，P0 已完成生产装配。**

    - 本类与 `load_directory()` 完整实现并覆盖单元测试；
    - **P0（Step 2-c）之后** `CaseApplication._assemble` 通过
      `SemanticsProfileRegistry.load_directory("config/semantics")` 装配，并把
      `{implementation.evaluator_id: profile}` 传进 `VerificationHost(profiles=...)`，
      于是 `POLICY_EVALUATES_TO` 的 Checker 拿到非 None 的 `SemanticsProfile`，
      不再返回 `SEMANTIC_PROFILE_UNCONFIRMED`（`all_profiles()` 提供遍历出口）。
    - 认证边界：只有 `platform_versions` 内的**精确版本**才被接受；空表 = 禁用档。
      出厂 YAML 是否认证某版本属于**外部一致性测试（conformance-声明）边界**，
      不是 YAML 单方面提升信任。

    依赖关系（谁来喂它）：

    ```text
    SemanticsProfile YAML  ──load_directory()──▶  Registry
                                                    │ all_profiles()
                                                    ▼
                                     CaseApplication _assemble（按 evaluator_id）
                                                    │
                                                    ▼
                                     VerificationHost(profiles={checker_id: profile})
                                                    │
                                                    ▼
                                     Checker(_policy) —— 需要非 None 的 profile
    ```
    """


    def __init__(self, profiles: tuple[SemanticsProfile, ...] = ()) -> None:
        self._profiles: dict[tuple[str, str], SemanticsProfile] = {}
        for profile in profiles:
            self.register(profile)

    def register(self, profile: SemanticsProfile) -> None:
        key = (profile.profile_id, profile.revision)
        if key in self._profiles:
            raise ValueError(f"duplicate SemanticsProfile: {key}")
        self._profiles[key] = profile

    def all_profiles(self) -> tuple[SemanticsProfile, ...]:
        """All registered profiles, in registration order (for assembly wiring)."""
        return tuple(self._profiles.values())

    @classmethod
    def load_directory(cls, directory: str | Path) -> SemanticsProfileRegistry:
        root = Path(directory)
        if not root.is_dir():
            raise FileNotFoundError(root)
        paths = sorted([*root.glob("*.yaml"), *root.glob("*.yml")])
        if not paths:
            raise ValueError(f"no SemanticsProfile YAML files in {root}")
        return cls(tuple(SemanticsProfile.from_yaml(path) for path in paths))

    def resolve(
        self,
        *,
        platform: str,
        platform_version: str,
        parser_version: str,
        predicate: str,
        afi_safi: str,
        stage: str,
        model_version: str,
        pinned_profile_id: str | None = None,
        pinned_digest: str | None = None,
    ) -> ProfileResolution:
        candidates = [
            profile
            for profile in self._profiles.values()
            if profile.platform == platform
            and platform_version in profile.platform_versions
            and parser_version in profile.parser.parser_versions
            and predicate in profile.scope.predicates
            and afi_safi in profile.scope.afi_safi
            and stage in profile.scope.stages
            and profile.implementation.model_version == model_version
        ]
        if not candidates:
            return ProfileResolution(None, "UNSUPPORTED_SEMANTICS", "No approved matching profile")
        if len(candidates) != 1:
            return ProfileResolution(
                None, "AMBIGUOUS_SEMANTICS_PROFILE", "Multiple profiles match; choose none"
            )
        selected = candidates[0]
        if (pinned_profile_id is None) != (pinned_digest is None):
            return ProfileResolution(
                None, "PROFILE_PIN_MISSING", "Both profile ID and digest must be pinned"
            )
        if pinned_profile_id is not None and (
            selected.profile_id != pinned_profile_id or selected.digest != pinned_digest
        ):
            return ProfileResolution(
                None, "PROFILE_PIN_MISMATCH", "Profile changed since evaluation was pinned"
            )
        return ProfileResolution(selected)
