"""Shared operator controls for diagnosis and advisory repair entry points."""

from collections.abc import Mapping
from os import environ
from pathlib import Path

from dotenv import dotenv_values

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import CaseStatus
from anthill.repair.contracts import RepairTask


def load_pipeline_config(dotenv_path: Path) -> dict[str, str | None]:
    return {**dotenv_values(dotenv_path), **environ}


def trace_action_tags_enabled(config: Mapping[str, str | None]) -> bool:
    return (config.get("TRACE_ACTION_TAGS") or "").strip().lower() in {"1", "true"}


def _enabled(config: Mapping[str, str | None], key: str, default: bool) -> bool:
    if key not in config:
        return default
    value = (config[key] or "").strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    raise ValueError(f"{key} must be true or false")


def deepseek_thinking_enabled(config: Mapping[str, str | None]) -> bool:
    return _enabled(config, "ANTHILL_DEEPSEEK_THINKING", True)


def pipeline_stages(config: Mapping[str, str | None]) -> tuple[bool, bool]:
    return _enabled(config, "ANTHILL_DIAGNOSE", True), _enabled(config, "ANTHILL_REPAIR", False)


def configured_repair_task(
    db_path: Path, *, case_id: str | None, question: str, change_devices: frozenset[str],
    case_prefix: str = "", goal: str | None = None, known_requirements: tuple[str, ...] = (),
) -> RepairTask:
    if not db_path.is_file():
        raise ValueError(f"state database does not exist: {db_path}")
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        if case_id is None:
            matches = [
                ref for ref in tx.case_ids()
                if ref.startswith(case_prefix) and tx.get(ref).task.question == question
            ]
            if len(matches) != 1:
                raise ValueError("--state-db must identify exactly one Case for the supplied task")
            case_id = matches[0]
        try:
            record = tx.get(case_id)
        except KeyError as exc:
            raise ValueError(f"Case not found in --state-db: {case_id}") from exc
    if record.task.question != question or not record.case_id.startswith(case_prefix):
        raise ValueError("The archived Case does not match the supplied task")
    rca = record.diagnosis_result
    if record.status is not CaseStatus.COMPLETED or rca is None:
        raise ValueError(
            f"Repair requires a completed diagnosis RCA (status={record.status})"
        )
    authorized = {device.upper() for device in change_devices}
    anchored = {anchor.device.upper() for anchor in rca.proposal.anchors}
    if not anchored or not anchored <= authorized:
        raise ValueError("The RCA must identify change devices within the configured repair scope")
    symptoms = "; ".join(item.description for item in record.task.goal.symptoms)
    return RepairTask(
        case_id=record.case_id,
        goal=goal or f"Restore the intended network behavior for: {symptoms}",
        change_devices=frozenset(anchored), known_requirements=known_requirements,
    )
