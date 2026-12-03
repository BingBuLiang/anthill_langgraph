#!/usr/bin/env python
"""
Run ADAPT against the CTBench fault-localization question #1 and score the result.

ADAPT's own graph never touches the network: with `ctbench_mode` enabled, command
outputs are resolved from the CTBench offline replay data (same canonicalization
as the scoring server) and the multi-agent workflow produces a structured final
answer that is then rendered in CTBench's strict `node;object;root cause` format
and scored against `q1_full_question_information.json::standard_answer`.

Usage:
    python run_ctbench_q1.py [--question 1] [--primary-device Core_SW_01] [--max-steps 8]
                             [--data-root <CTBench_question dir>] [--server-source <server_clean_c.py>]
                             [--question-json <q1_full_question_information.json>]
                             [--out <dir>] [--seed 0]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_ai import Agent

# Make the adapt-main project directory importable.
BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
os.chdir(BASE_DIR)

load_dotenv()

import graph  # noqa: E402  (constructs the LangGraph + all agents)
import ctbench_prompts  # noqa: E402
from ctbench_driver import CTBenchResolver, default_data_root  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("run_ctbench_q1")

DEFAULT_DATA_ROOT = str(default_data_root())
DEFAULT_QUESTION_JSON = os.path.join(DEFAULT_DATA_ROOT, "q1_full_question_information.json")

# --------------------------------------------------------------------------- CLI


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--question", type=int, default=1)
    p.add_argument("--primary-device", default="Core_SW_01")
    p.add_argument("--max-steps", type=int, default=8)
    p.add_argument("--data-root", default=DEFAULT_DATA_ROOT)
    p.add_argument("--server-source", default=os.getenv("CTBENCH_SERVER_SOURCE", ""))
    p.add_argument("--question-json", default=DEFAULT_QUESTION_JSON)
    p.add_argument("--out", default=str(BASE_DIR))
    p.add_argument("--result-json", default="", help="Skip the agent run; format+score an existing workbench/results_*.json payload.")
    p.add_argument("--dry-run", action="store_true", help="Resolve golden-path commands only (no LLM).")
    return p.parse_args()


# ---------------------------------------------------------------------- scoring


def load_standard_answer(question_json: str) -> list[str]:
    with open(question_json, "r", encoding="utf-8") as f:
        data = json.load(f)
    raw = data.get("standard_answer", {}).get("raw", "")
    return [ln.strip() for ln in raw.splitlines() if ln.strip()]


def load_root_cause_vocab(question_json: str) -> list[str]:
    """Extract the CTBench root-cause vocabulary from the question text.

    The question enumerates route-fault and port-fault root causes as numbered
    items, e.g. "(1) blackhole route; (2) missing static route; ...".  We parse
    those canonical phrases so extracted candidates can be normalized to exactly
    one of them (never a free-text paraphrase with annotations).
    """
    with open(question_json, "r", encoding="utf-8") as f:
        data = json.load(f)
    text = data.get("question", {}).get("text", "") or ""
    vocab: list[str] = []
    for m in re.finditer(r"\(\d+\)\s+([^;)\n]+)", text):
        item = m.group(1).strip()
        if item and item not in vocab:
            vocab.append(item)
    return vocab


def best_vocab_cause(raw: str, vocab: list[str]) -> str | None:
    """Return the vocabulary phrase that `raw` most specifically realizes.

    Handles appended annotations ('interface IP error (alternatively ...)'),
    trailing punctuation and capitalization differences.  Falls back to the raw
    text trimmed when nothing in the vocabulary matches.
    """
    raw = re.sub(r"\s+", " ", raw).strip().rstrip(".。\"' “”")
    if not raw:
        return None
    lowered = raw.lower()

    # 1) Exact / longest-prefix match against the question's vocabulary.
    for v in sorted(vocab, key=len, reverse=True):
        if lowered.startswith(v.lower()):
            rest = raw[len(v):]
            if rest == "" or rest[0] in " \t(。.,;:：/":
                return v

    # 2) Longest whole-phrase occurrence anywhere inside the text (word-boundary
    #    aware), for free-text causes like "An interface IP error occurred...".
    for v in sorted(vocab, key=len, reverse=True):
        m = re.search(rf"(?<![A-Za-z0-9]){re.escape(v.lower())}(?![A-Za-z0-9])", lowered)
        if m:
            return v

    # 3) No vocabulary hit: cut any parenthesized annotation and trim punctuation.
    cut = raw.split("(", 1)[0].strip().rstrip(".。,\";:：")
    return cut or None


def score_answers(predicted: list[str], expected: list[str]) -> dict:
    """Exact-line matching (CTBench evaluates exact per-line answers)."""
    exp_set = {ln for ln in expected if ln.strip()}
    pre_set = {ln for ln in predicted if ln.strip()}
    matched = {ln for ln in pre_set if ln in exp_set}
    return {
        "expected_faults": list(exp_set),
        "predicted_faults": list(pre_set),
        "exact_matches": sorted(matched),
        "extra_lines": sorted(pre_set - exp_set),
        "missing_lines": sorted(exp_set - pre_set),
        "exact_score": len(matched),
        "expected_count": len(exp_set),
        "predicted_count": len(pre_set),
        "precision": (len(matched) / len(pre_set)) if pre_set else 0.0,
        "recall": (len(matched) / len(exp_set)) if exp_set else 0.0,
        "f1": (2 * len(matched) / (len(pre_set) + len(exp_set))) if pre_set or exp_set else 0.0,
    }


# ------------------------------------------------------------------------- output


def validate_line(line: str) -> str | None:
    """Return a normalized answer line if it conforms, else None."""
    line = line.strip()
    parts = line.split(";")
    if len(parts) != 3:
        return None
    node, obj, cause = (p.strip() for p in parts)
    if not node or not obj or not cause:
        return None
    # English characters only, no internal spaces adjacent to ';'.
    if not re.fullmatch(r"[A-Za-z0-9_\-./]+", node):
        return None
    # Reject whitespace immediately before/after a semicolon (must be "a;b;c").
    if re.search(r"\s+;|;\s+|\t", line):
        return None
    # Reject column-placeholder/header lines ("node;object;root cause").
    if node.lower() == "node" or obj.lower() in ("object", "destination", "affected object") \
            or cause.lower().startswith("root cause"):
        return None
    return f"{node};{obj};{cause}"


class CtbenchFault(BaseModel):
    node: str = Field(..., description="Fault node / device hostname")
    object: str = Field(..., description="Affected object (interface, destination IP, ...)")
    root_cause: str = Field(..., description="Most specific fault root cause")


class CtbenchAnswer(BaseModel):
    faults: list[CtbenchFault] = Field(..., description="Ordered list of localized faults")


FORMATTER_PROMPT = """\
You are a strict answer formatter for the CTBench fault-localization benchmark.

Given the full diagnostic transcript below, produce the final fault-localization
answer. Requirements:
- One fault per output entry.
- node = fault device hostname exactly as it appears in the transcript.
- object = the affected object (interface name, or destination IP for route faults).
- root_cause = the most specific cause, in the benchmark's own vocabulary
  (e.g. "interface IP error", "shutdown", "missing static route", ...). Lower-case
  except for acronyms such as "IP".
- Do NOT invent faults that are not supported by the evidence.
{extra_format}
Transcript data (JSON):
```json
{transcript}
```"""


async def build_answer(resolver: CTBenchResolver, transcript: dict, model: str, vocab: list[str]) -> list[str]:
    """Ask the LLM to render the final answer lines from the transcript."""
    extra = ""
    system_extra = ctbench_prompts.build_conclusion_instructions({})
    extra = f"\n{system_extra}\n"
    vocab_hint = "\n".join(f"- {v}" for v in vocab) if vocab else "(none known)"

    agent = Agent(
        model or os.getenv("SMALL_MODEL", "openai:gpt-4.1-mini"),
        system_prompt=FORMATTER_PROMPT,
        output_type=CtbenchAnswer,
        retries=2,
    )
    try:
        result = await agent.run(
            FORMATTER_PROMPT.format(
                extra_format=extra + f"\nAllowed root-cause vocabulary (choose the most specific match):\n{vocab_hint}\n",
                transcript=json.dumps(transcript, ensure_ascii=False, default=str, indent=2),
            )
        )
        faults = result.output.faults
        lines = []
        for f in faults:
            cause = best_vocab_cause(f.root_cause, vocab)
            if not cause:
                continue
            line = validate_line(f"{f.node};{f.object};{cause}")
            if line and line not in lines:
                lines.append(line)
        return lines
    except Exception as e:  # pragma: no cover - fall back to regex extraction
        logger.warning("Formatter agent failed (%s); using regex fallback", e)
        return extract_lines_regex(adapt_output_text(transcript), vocab)


# ------------------------------------------------------------------- transcript


def build_transcript(payload: dict) -> dict:
    """Assemble the full diagnostic transcript for the answer formatter."""
    return {
        "question_text": payload.get("alert_raw_data", ""),
        "fault_summary": payload.get("fault_summary"),
        "device_facts": payload.get("device_facts"),
        "action_plan": payload.get("action_plan", []),
        "action_plan_history": payload.get("action_plan_history", []),
        "action_executor_history": payload.get("action_executor_history", []),
        # result_summary is ADAPT's authoritative final output node; the
        # answer formatter must treat it as ground truth over earlier stages.
        "result_summary": payload.get("result_summary"),
    }


def adapt_output_text(transcript: dict) -> str:
    """Flatten only ADAPT's *produced* fields (excludes question text, whose
    embedded example lines must never leak into the answer as false faults)."""
    out = {
        "fault_summary": transcript.get("fault_summary"),
        "device_facts": transcript.get("device_facts"),
        "action_plan": transcript.get("action_plan"),
        "action_plan_history": transcript.get("action_plan_history"),
        "action_executor_history": transcript.get("action_executor_history"),
        "result_summary": transcript.get("result_summary"),
    }
    return json.dumps(out, ensure_ascii=False, default=str)


def extract_lines_regex(text: str, vocab: list[str]) -> list[str]:
    """Deterministic fallback: pull `node;object;cause` lines from ADAPT output.

    ``text`` must already exclude question text so its example lines cannot be
    misread as localized faults.  The captured cause is normalized against the
    question's root-cause vocabulary so free-text annotations never leak in.
    """
    found: list[str] = []
    for m in re.finditer(
        r"([A-Za-z0-9_][A-Za-z0-9_\-./]*)\s*;\s*([A-Za-z0-9_][A-Za-z0-9_\-./]*)\s*;\s*"
        r"([A-Za-z0-9]((?!;)[^\"\n]){2,120})",
        text,
    ):
        cause = best_vocab_cause(m.group(3), vocab)
        if not cause:
            continue
        line = validate_line(f"{m.group(1)};{m.group(2)};{cause}")
        if line and line not in found:
            found.append(line)
    return found


def latest_workbench_result(out_dir: Path) -> Path | None:
    wb = Path(out_dir) / "workbench"
    if not wb.exists():
        return None
    files = sorted(wb.glob("results_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


# --------------------------------------------------------------------- main run


async def run(args: argparse.Namespace) -> int:
    # Load the CTBench question text to use as the initial 'alert'.
    with open(args.question_json, "r", encoding="utf-8") as f:
        question = json.load(f)
    question_text = question.get("question", {}).get("text", "")

    cfg = {
        "question": args.question,
        "primary_device": args.primary_device,
        "data_root": args.data_root,
        "server_source": args.server_source,
    }

    # Sanity check the replay data before spending any tokens.
    resolver = CTBenchResolver(question=args.question, data_root=args.data_root, server_source=args.server_source or None)
    if args.primary_device not in resolver.devices:
        logger.error("primary device %s not present in Q%d devices", args.primary_device, args.question)
        return 2
    logger.info("CTBench Q%d loaded: %d devices, primary=%s", args.question, len(resolver.devices), args.primary_device)

    if args.dry_run:
        # Resolve the golden-path command set without invoking any LLM.
        for cmd in [
            "display ip interface brief",
            "display current-configuration",
            "display vrrp verbose",
            "display interface brief",
            "display vlan",
            "display lldp neighbor brief",
        ]:
            out = resolver.resolve(args.primary_device, cmd).splitlines()[0]
            print(f"OK  {args.primary_device} :: {cmd:<45} -> {out}")
        return 0

    result_path: Path | None = None
    if args.result_json:
        # Re-score an existing workflow result payload without running the graph.
        result_path = Path(args.result_json)
        if not result_path.exists():
            logger.error("Requested result payload not found: %s", result_path)
            return 2
        logger.info("Reusing existing result payload: %s", result_path)
    else:
        settings = graph.load_settings("configuration/settings.yml") or {}
        settings.update(
            {
                "ctbench_mode": True,
                "test_mode": False,
                "simulation_mode": True,  # keep the graph on the offline (non-SSH) path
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

        initial_state = {
            "latest_user_message": question_text,
            "settings": settings,
        }

        thread_id = f"ctbench_q{args.question}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 50}

        logger.info("== Starting ADAPT CTBench run ==")
        states = []
        async for state in graph.agentic_flow.astream(initial_state, config, stream_mode="values"):
            states.append(state)
        logger.info("== Workflow finished (%d states) ==", len(states))

        # Result summary writes workbench/results_*.json; use the newest one.
        result_path = latest_workbench_result(Path(args.out))
        if result_path is None and states:
            # Fallback: reconstruct from the last state that still carries data.
            payload = next((s for s in reversed(states) if s.get("fault_summary")), {})
            result_path_local = Path(args.out) / "workbench" / ("results_ctbench_fallback.json")
            result_path_local.parent.mkdir(exist_ok=True)
            with open(result_path_local, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in payload.items() if k != "messages"}, f, ensure_ascii=False, default=str, indent=2)
            result_path = result_path_local

    if result_path is None:
        logger.error("No workflow result payload produced.")
        return 3

    with open(result_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    transcript = build_transcript(payload)
    expected = load_standard_answer(args.question_json)

    if args.dry_run:  # pragma: no cover
        return 0

    # Authoritative source: ADAPT's own produced fields (result_summary first).
    # Deterministic extraction runs first (vocabulary-normalized); the LLM
    # formatter is a secondary pass only if no valid line was found.
    vocab = load_root_cause_vocab(args.question_json)
    predicted = extract_lines_regex(adapt_output_text(transcript), vocab)
    if not predicted:
        predicted = await build_answer(resolver, transcript, model=os.getenv("SMALL_MODEL"), vocab=vocab)

    score = score_answers(predicted, expected)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    ans_path = Path(args.out) / f"CTBench_answers_q{args.question}.txt"
    with open(ans_path, "w", encoding="utf-8") as f:
        f.write("\n".join(predicted) + ("\n" if predicted else ""))
    score_path = Path(args.out) / f"CTBench_score_q{args.question}_{ts}.json"
    with open(score_path, "w", encoding="utf-8") as f:
        json.dump({"question": args.question, "result_payload": str(result_path.name), "score": score}, f, ensure_ascii=False, indent=2)

    print("\n==== CTBench Q%d answer ====" % args.question)
    print("\n".join(predicted) if predicted else "(none)")
    print("\n==== Standard answer ====")
    print("\n".join(expected) if expected else "(none)")
    print("\n==== Score ====")
    print(json.dumps({k: v for k, v in score.items() if k != "predicted_faults"}, ensure_ascii=False, indent=2))
    print(f"\nAnswer file: {ans_path}")
    print(f"Score file : {score_path}")
    return 0


def main() -> int:
    args = parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
