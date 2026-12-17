#!/usr/bin/env python
"""Run ADAPT on CTBench replay data and score its unchanged final diagnosis.

Scoring is local, deterministic, case-sensitive exact matching. It is NOT
claimed to match the unverified official scorer's case/normalization policy.
Only result_summary.root_cause is eligible; historical findings are not answers.
No formatter model is called. --result-json rescoring never imports the graph,
constructs agents or loads the replay server. Every invocation writes a new,
exclusive output directory below --out and never overwrites previous results.

Usage:
    python run_ctbench_q1.py --question 1 --max-steps 8 --out qa_runs
    python run_ctbench_q1.py --result-json <saved-result.json> --out qa_runs
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
os.chdir(BASE_DIR)
load_dotenv()

from ctbench_trace import Trace, use_trace  # noqa: E402
from ctbench_driver import default_data_root  # noqa: E402
from ctbench_scoring import (  # noqa: E402
    MissingFinalResult,
    SCORING_POLICY,
    extract_final_answers,
    score_answers,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("run_ctbench_q1")

try:
    DEFAULT_DATA_ROOT = str(default_data_root())
except FileNotFoundError:
    # Explicit --question-json/--result-json works without replay data installed.
    DEFAULT_DATA_ROOT = ""
DEFAULT_QUESTION_JSON = os.path.join(DEFAULT_DATA_ROOT, "q1_full_question_information.json")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--question", type=int, default=1)
    p.add_argument("--primary-device", default="", help="Optional replay fallback for unqualified commands; required for --dry-run. Not a diagnosis target.")
    p.add_argument("--max-steps", type=int, default=8)
    p.add_argument("--data-root", default=DEFAULT_DATA_ROOT)
    p.add_argument("--server-source", default=os.getenv("CTBENCH_SERVER_SOURCE", ""))
    p.add_argument("--question-json", default=DEFAULT_QUESTION_JSON)
    p.add_argument("--out", default=str(BASE_DIR), help="Parent of a new, unique run/rescore output directory.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--result-json", default="", help="Score only the final root_cause from this exact saved payload; no LLM or replay calls.")
    mode.add_argument("--dry-run", action="store_true", help="Resolve offline probe commands only (no LLM).")
    p.add_argument("--trace", action="store_true", help="Write local timestamped runtime JSON/JSONL and a readable timeline (new runs only).")
    args = p.parse_args(argv)
    if args.trace and (args.dry_run or args.result_json):
        p.error("--trace requires a new diagnosis; saved results have no new runtime events")
    return args


def load_standard_answer(question_json: str) -> list[str]:
    with open(question_json, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    raw = data.get("standard_answer", {}).get("raw", "")
    if not isinstance(raw, str):
        raise ValueError("standard_answer.raw must be a string")
    # Strip line endings / outer whitespace only; retain the reference's case.
    return [line.strip() for line in raw.splitlines() if line.strip()]


def load_root_cause_vocab(question_json: str) -> list[str]:
    """Read category names; never use substring matches to repair predictions."""
    with open(question_json, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    text = data.get("question", {}).get("text", "") or ""
    vocab: list[str] = []
    for match in re.finditer(r"\(\d+\)\s+([^;)\n]+)", text):
        item = match.group(1).strip()
        # The last numbered category can end a sentence followed by instructions.
        # These are sentence boundaries, not part of a category name.
        item = re.split(r"\.\s|\.$", item, maxsplit=1)[0].strip()
        if item and item not in vocab:
            vocab.append(item)
    return vocab


def create_run_directory(out: str, question: int, rescoring: bool) -> tuple[Path, str]:
    kind = "rescore" if rescoring else "run"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_id = f"ctbench_q{question}_{kind}_{stamp}_{uuid4().hex[:8]}"
    directory = Path(out).resolve() / run_id
    directory.mkdir(parents=True, exist_ok=False)
    return directory, run_id


def load_final_result(path: Path) -> dict:
    """Read the exact bound payload, refusing missing/incomplete graph output."""
    if not path.is_file():
        raise MissingFinalResult(f"No result was written to this run's exact path: {path}")
    with path.open("r", encoding="utf-8-sig") as f:
        payload = json.load(f)
    summary = payload.get("result_summary") if isinstance(payload, dict) else None
    if not isinstance(summary, dict) or not isinstance(summary.get("root_cause"), str):
        raise MissingFinalResult(f"Payload lacks result_summary.root_cause: {path}")
    return payload


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def run(args: argparse.Namespace) -> int:
    trace = Trace() if getattr(args, "trace", False) else None
    if trace is None:
        return await _run(args, None)
    exit_code = None
    error = None
    try:
        with use_trace(trace):
            exit_code = await _run(args, trace)
        return exit_code
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        try:
            trace.finalize(exit_code=exit_code, exception=error)
        except OSError:
            logger.warning("Could not finalize CTBench trace files", exc_info=True)


async def _run(args: argparse.Namespace, trace: Trace | None) -> int:
    question_path = Path(args.question_json).resolve()
    with question_path.open("r", encoding="utf-8-sig") as f:
        question = json.load(f)
    question_text = question.get("question", {}).get("text", "")
    result_path: Path
    run_dir: Path
    run_id: str

    if args.result_json:
        # An explicit saved payload is the ONLY source in rescore mode. Do this
        # before imports/sanity checks that could instantiate agents or replay.
        result_path = Path(args.result_json).resolve()
        try:
            payload = load_final_result(result_path)
        except (MissingFinalResult, OSError, ValueError) as exc:
            logger.error("Cannot score saved result: %s", exc)
            return 3
        run_dir, run_id = create_run_directory(args.out, args.question, rescoring=True)
        logger.info("Offline rescoring exact saved payload: %s", result_path)
    else:
        from ctbench_driver import CTBenchResolver

        resolver = CTBenchResolver(question=args.question, data_root=args.data_root, server_source=args.server_source or None)
        if (args.dry_run or args.primary_device) and args.primary_device not in resolver.devices:
            logger.error("primary device %s not present in Q%d devices", args.primary_device, args.question)
            return 2
        logger.info("CTBench Q%d loaded: %d devices, primary=%s", args.question, len(resolver.devices), args.primary_device)
        if args.dry_run:
            for cmd in [
                "display ip interface brief",
                "display current-configuration",
                "display interface brief",
                "display vlan",
                "display lldp neighbor brief",
            ]:
                replay = resolver.resolve_result(args.primary_device, cmd)
                lines = replay.raw_output.splitlines()
                print(f"{replay.status} capture_found={replay.capture_found}  {args.primary_device} :: {cmd:<45} -> {lines[0] if lines else '(empty output)'}")
            # Exit 0 means the lookup probe completed, not that every command
            # succeeded. Each command carries its own explicit replay status.
            return 0

        # These imports construct the graph/model agents and are intentionally
        # absent from offline rescoring and the dry-run command lookup path.
        import graph
        import ctbench_prompts

        cfg = {
            "question": args.question,
            "primary_device": args.primary_device,
            "data_root": args.data_root,
            "server_source": args.server_source,
        }
        settings = graph.load_settings("configuration/settings.yml") or {}
        settings.update(
            {
                "ctbench_mode": True,
                "test_mode": False,
                "simulation_mode": True,
                "test_name": "",
                "debug_mode": True if os.getenv("ADAPT_DEBUG") else False,
                "step_mode": False,
                "adaptive_mode": False,
                "max_steps": args.max_steps,
                "ctbench_question": args.question,
                "ctbench_primary_device": args.primary_device,
                "ctbench_data_root": args.data_root,
                "ctbench_server_source": args.server_source,
                "golden_rules": ctbench_prompts.build_golden_rules(cfg),
                "custom_instructions": ctbench_prompts.build_custom_instructions(cfg),
            }
        )
        # Output binding lives in RunnableConfig, NOT model-visible settings.
        # No newest-file scan and no reconstruction from an intermediate state.
        run_dir, run_id = create_run_directory(args.out, args.question, rescoring=False)
        if trace is not None:
            trace.bind(run_dir, run_id, question=args.question, max_steps=args.max_steps)
        # The unique parent identifies this invocation; repeating the ID in the
        # filename can exceed Windows path limits under a deeply nested --out.
        result_path = run_dir / "workbench" / "results.json"
        initial_state = {"latest_user_message": question_text, "settings": settings}
        config = {
            "configurable": {"thread_id": run_id, "ctbench_result_path": str(result_path)},
            "recursion_limit": 50,
        }
        logger.info("== Starting ADAPT CTBench run; result bound to %s ==", result_path)
        state_count = 0
        async for _state in graph.agentic_flow.astream(initial_state, config, stream_mode="values"):
            state_count += 1
        logger.info("== Workflow finished (%d states) ==", state_count)
        try:
            payload = load_final_result(result_path)
        except (MissingFinalResult, OSError, ValueError) as exc:
            logger.error("This run produced no valid final result; no score written: %s", exc)
            return 3

    expected = load_standard_answer(str(question_path))
    extraction = extract_final_answers(payload, load_root_cause_vocab(str(question_path)))
    predicted = extraction["predicted"]
    score = score_answers(predicted, expected)
    ans_path = run_dir / f"CTBench_answers_q{args.question}.txt"
    score_path = run_dir / f"CTBench_score_q{args.question}.json"
    with ans_path.open("x", encoding="utf-8") as f:
        f.write("\n".join(predicted) + ("\n" if predicted else ""))
    report = {
        "question": args.question,
        "run_id": run_id,
        "source_kind": "saved_result_rescore" if args.result_json else "new_graph_run",
        "result_payload": str(result_path),
        "result_payload_sha256": sha256_file(result_path),
        "question_json": str(question_path),
        "question_json_sha256": sha256_file(question_path),
        "scoring_policy": SCORING_POLICY,
        "extraction": extraction,
        "score": score,
    }
    with score_path.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    if trace is not None:
        trace.emit("ctbench_scored", f1=score["f1"], exact_score=score["exact_score"],
                   expected_count=score["expected_count"], predicted=predicted,
                   extraction_status=extraction["status"], scoring_policy=SCORING_POLICY["name"])

    print("\n==== CTBench Q%d answer (local strict scoring) ====" % args.question)
    print("\n".join(predicted) if predicted else "(none)")
    print(f"Extraction status: {extraction['status']}")
    print("\n==== Standard answer ====")
    print("\n".join(expected) if expected else "(none)")
    print("\n==== Local strict score (official normalization not verified) ====")
    print(json.dumps({k: v for k, v in score.items() if k != "predicted_faults"}, ensure_ascii=False, indent=2))
    print(f"\nAnswer file: {ans_path}")
    print(f"Score file : {score_path}")
    return 0


def main() -> int:
    return asyncio.run(run(parse_args()))


if __name__ == "__main__":
    sys.exit(main())
