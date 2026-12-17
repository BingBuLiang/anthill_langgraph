"""Freeze code and public inputs, then reserve one authorized slot exclusively."""

import hashlib
import json
import sys
from pathlib import Path

QUESTIONS = (1, 37)
MODES = {"batch1": ("off",), "batch2": ("fulltext", "card")}
INDEX_SHA = "d5a4a78e93e70ae272e95e61676cb469ffb2ea19184c6d6578ad8ae20e437f93"


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def create(path: Path, row: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(row, stream, sort_keys=True, indent=2)
        stream.write("\n")


def append(path: Path, row: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")


def code_pins(repo: Path) -> dict[str, str]:
    files = [
        repo / "scripts/run_ctbench_indexed.py",
        repo / "pyproject.toml",
        *sorted((repo / "scripts/ctbench_eval").glob("*.py")),
        *(
            p
            for p in sorted((repo / "src/anthill").rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        ),
        *(p for p in sorted((repo / "docs/paper_kb").glob("*.json")) if p.is_file()),
    ]
    pins = {}
    for file in files:
        if file.is_symlink() or not file.resolve().is_relative_to(repo.resolve()):
            raise ValueError("untrusted code pin")
        pins[file.relative_to(repo).as_posix()] = sha(file)
    return pins


def digest(values) -> str:
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(),
    ).hexdigest()


def public_pin(index: Path, number: int) -> dict:
    from anthill.ctbench.indexed_replay import load_indexed_case

    if number not in QUESTIONS or sha(index) != INDEX_SHA:
        raise ValueError("unsupported public replay index or question")
    case, env, meta = load_indexed_case(index, "RCA", number)
    if meta.get("parser_metadata", {}).get("status") != "ATTESTED":
        raise ValueError("unattested observation parser")
    catalog = [
        [device, command, sha(path)] for (device, command), path in sorted(env.client.files.items())
    ]
    public = case.public_payload()
    if not catalog or set(public) != {
        "question",
        "scenario_id",
        "question_number",
        "excluded_fault_devices",
    }:
        raise ValueError("invalid public projection")
    if public["question_number"] != number or not isinstance(public["question"], str):
        raise ValueError("question mismatch")
    return {
        "index_sha256": INDEX_SHA,
        "catalog_sha256": digest(catalog),
        "public_sha256": digest(public),
        "source_captures": len(catalog),
        "parser_metadata": meta["parser_metadata"],
    }


def effective_budgets(dotenv: Path) -> dict:
    import inspect
    import os
    import re
    import tomllib

    from dotenv import dotenv_values

    from anthill.case.application import DEFAULT_QUOTAS, VerificationCaseApplication
    from anthill.case.orchestration.dynamic_scoping import (
        DELEGATED_SCOPING_LIMITS,
        INITIAL_SCOPING_LIMITS,
    )
    from anthill.diagnosis.agents.structured import CASE_MODEL_CALL_LIMIT, CASE_MODEL_SECONDS

    setting = "ANTHILL_MODEL_CONTEXT_TOKENS"
    raw = os.environ.get(setting, dotenv_values(dotenv).get(setting))
    if raw and not re.fullmatch(r"[1-9][0-9]{0,8}", raw.strip()):
        raise ValueError("invalid model context override")
    params = inspect.signature(VerificationCaseApplication).parameters
    definitions = Path(inspect.getfile(VerificationCaseApplication)).parents[1] / (
        "diagnosis/agents/definitions"
    )
    with (definitions / "diagnosis.toml").open("rb") as stream:
        gda_turns = tomllib.load(stream)["max_turns"]

    def bounds(limits):
        return {key: getattr(limits, key) for key in ("max_calls", "max_reads", "seconds")}

    return {
        "case_calls": CASE_MODEL_CALL_LIMIT,
        "case_seconds": min(params["wall_time_seconds"].default, CASE_MODEL_SECONDS),
        "context_limit_tokens": int(raw) if raw else None,
        "host_read_budget": {k.value: v for k, v in DEFAULT_QUOTAS.items()},
        "initial_scoping": bounds(INITIAL_SCOPING_LIMITS),
        "delegated_scoping": bounds(DELEGATED_SCOPING_LIMITS),
        "gda_turns": gda_turns,
        "verification_rounds": params["max_rounds"].default,
    }


def freeze(repo: Path, index: Path, phase: str, assets: dict, dotenv: Path) -> dict:
    import httpx
    import openai

    if phase not in MODES:
        raise ValueError("invalid phase")
    return {
        "phase": phase,
        "modes": list(MODES[phase]),
        "requests_per_flow": 40,
        "campaign_maximum_requests": 240,
        "body_limit": 1024**2,
        "settings": dict(model="deepseek-flash", temperature=0, thinking=False, max_tokens=6000),
        "code": code_pins(repo),
        "replay": {str(n): public_pin(index, n) for n in QUESTIONS},
        "assets": assets,
        "budgets": effective_budgets(dotenv),
        "interpreter": sys.version.split()[0],
        "openai": openai.__version__,
        "httpx": httpx.__version__,
    }


def reserve(campaign: Path, phase: str, mode: str, number: int) -> Path:
    if mode not in MODES.get(phase, ()) or number not in QUESTIONS:
        raise ValueError("unapproved slot")
    if phase == "batch2" and not all(
        (campaign / f"batch1-off-{q}" / "ended.json").is_file() for q in QUESTIONS
    ):
        raise ValueError("phase one must terminate first")
    path = campaign / f"{phase}-{mode}-{number}"
    path.mkdir(mode=0o700, exist_ok=False)
    return path
