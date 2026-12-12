"""Shared operator controls for diagnosis entry points."""

from collections.abc import Mapping
from os import environ
from pathlib import Path

from dotenv import dotenv_values



def load_pipeline_config(dotenv_path: Path) -> dict[str, str | None]:
    return {**dotenv_values(dotenv_path), **environ}


def trace_action_tags_enabled(config: Mapping[str, str | None]) -> bool:
    return (config.get("TRACE_ACTION_TAGS") or "").strip().lower() in {"1", "true"}


def config_enabled(config: Mapping[str, str | None], key: str, default: bool) -> bool:
    if key not in config:
        return default
    value = (config[key] or "").strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    raise ValueError(f"{key} must be true or false")


def deepseek_thinking_enabled(config: Mapping[str, str | None]) -> bool:
    return config_enabled(config, "ANTHILL_DEEPSEEK_THINKING", True)

def diagnosis_enabled(config: Mapping[str, str | None]) -> bool:
    return config_enabled(config, "ANTHILL_DIAGNOSE", True)
