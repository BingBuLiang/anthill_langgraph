"""Run CTBench diagnosis through its API, or probe the adapter without an LLM."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from uuid import uuid4

from anthill.composition import build_initialization_service, build_reasoning_store
from anthill.ctbench import CTBenchCase, CTBenchClient, CTBenchSession
from anthill.diagnosis.initialization.validator import ExecutionPolicy
from anthill.infrastructure.agent_backends.openai_ctbench import OpenAICTBenchDiagnosisRunner
from anthill.runtime.diagnosis import execute_diagnosis
from anthill.runtime.diagnosis_export import export_diagnosis_graphs
from anthill.runtime.feedback_budget import ModelBudget
from anthill.runtime.model_verification import ModelVerifier
from anthill.runtime.model_judge import ModelJudge
from anthill.runtime.model_repair import add_repair_arguments, build_repair_stage, validate_repair_arguments


async def run(args, directory):
    case = CTBenchCase.load(args.input)
    session = CTBenchSession(CTBenchClient(args.server, timeout=args.timeout), case.question_number, directory,
                             max_queries=args.max_queries, denied_devices=args.deny_query_device)
    inventory = await session.connect()
    (directory / "public_question.json").write_text(json.dumps(case.public_payload(), ensure_ascii=False, indent=2), "utf-8")
    print(f"ctbench_run_dir={directory.resolve()}")
    print(f"ctbench_inventory={json.dumps(inventory, ensure_ascii=False)}")
    if args.probe:
        result = await session.execute(*args.probe)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.search and result.get("request_id"):
            print(json.dumps(session.output(result["request_id"], "search", query=args.search), ensure_ascii=False, indent=2))
        return 0 if result["status"] == "SUCCESS" else 2
    db = directory / "state.sqlite3"
    initialization = build_initialization_service(
        db_path=db, model=args.model, scoping_model=args.scoping_model,
        execution_policy=ExecutionPolicy(
            max_initial_diagnosis_agents=1, observation_scope=tuple(inventory["devices"]),
            fault_search_scope=tuple(device for device in session.devices if device not in case.excluded_fault_devices),
        ),
    )
    # The synchronous scoping adapter owns its event loop (asyncio.run).
    # Keep it off the active diagnosis/API loop.
    initialized = await asyncio.to_thread(initialization.initialize, case.task_payload())
    if not initialized.agents:
        raise ValueError(initialized.error or initialized.clarification_reason or "No diagnosis agent initialized")
    parent = initialized.agents[0]
    store = build_reasoning_store(db_path=db)
    budget = ModelBudget(args.model_calls, args.model_output_tokens)
    runner = OpenAICTBenchDiagnosisRunner(case, session, model_budget=budget)
    verifier = ModelVerifier(session, model_budget=budget, model=getattr(args, "verifier_model", None) or args.model,
                             max_queries=getattr(args, "verification_queries", 12),
                             max_turns=getattr(args, "verification_turns", 40),
                             timeout_seconds=getattr(args, "verification_seconds", 300))
    judge = None if getattr(args, "skip_judge", False) else ModelJudge(session, model_budget=budget,
        model=getattr(args, "judge_model", None) or args.model, max_nodes=getattr(args, "judge_max_nodes", 128),
        timeout_seconds=getattr(args, "judge_seconds", 300))
    execution = await execute_diagnosis(parent, runner, reasoning_store=store,
        trace_id=str(uuid4()), verification_stage=verifier, judging_stage=judge,
        repair_stage=build_repair_stage(args, session, budget))
    state = store.load(execution.trace_id)
    answer_event = next(dict(event.metadata) for event in reversed(state.events)
                        if dict(event.metadata).get("phase") == "ctbench_model_answer")
    (directory / "candidate_answer.txt").write_text(answer_event["answer"], "utf-8")
    (directory / "candidate_faults.json").write_text(json.dumps(runner.candidate_faults, ensure_ascii=False, indent=2), "utf-8")
    # Candidate files preserve Diagnosis proposals. The final answer contains only
    # candidates whose exact hypothesis survived independent model review.
    reports = verifier.reports(state)
    reviewed = []
    confidence = (execution.final_report or {}).get("confidence", {})
    scores = {row["node_id"]: row for row in confidence.get("nodes", [])}
    declarations = next(json.loads(dict(event.metadata)["claim_ids"]) for event in state.events
                        if dict(event.metadata).get("phase") == "initial_diagnosis_committed")
    for candidate in runner.candidate_faults:
        claim_id = declarations.get(candidate["hypothesis_key"])
        claim = state.claims.get(claim_id)
        reviewed.append({**candidate, "hypothesis_id": claim_id,
                         "assessment": str(claim.status) if claim else "UNKNOWN", "assessment_method": "LLM_REVIEW",
                         "confidence": scores.get(f"claim:{claim_id}")})
    answer = "\n".join(";".join(row[key] for key in ("device", "object", "root_cause"))
                       for row in reviewed if row["assessment"] == "SUPPORTED")
    (directory / "final_answer.txt").write_text(answer, "utf-8")
    (directory / "reviewed_faults.json").write_text(json.dumps(reviewed, ensure_ascii=False, indent=2), "utf-8")
    (directory / "verification_report.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2), "utf-8")
    (directory / "final_report.json").write_text(json.dumps(execution.final_report, ensure_ascii=False, indent=2), "utf-8")
    export_diagnosis_graphs(execution, state, reports, directory, args.export_graphs, question=case.question)
    print("answer_assessment=LLM_REVIEW")
    print(f"candidate_answer={directory / 'candidate_answer.txt'}")
    print(f"final_answer={directory / 'final_answer.txt'}")
    return 0


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, default=root / "CTBench_question/q1_full_question_information.json")
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--export-graphs", type=Path)
    parser.add_argument("--probe", nargs=2, metavar=("DEVICE", "COMMAND"))
    parser.add_argument("--search", help="Search one archived output page in probe mode")
    parser.add_argument("--max-queries", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--deny-query-device", action="append", default=[])
    parser.add_argument("--model")
    parser.add_argument("--scoping-model")
    parser.add_argument("--verifier-model", help="Verifier model (defaults to --model or the Verifier role default)")
    parser.add_argument("--judge-model", help="Judge model (defaults to --model or the Judge role default)")
    parser.add_argument("--judge-max-nodes", type=int, default=128)
    parser.add_argument("--judge-seconds", type=float, default=300)
    parser.add_argument("--skip-judge", action="store_true", help="Skip confidence scoring after verification")
    parser.add_argument("--verification-queries", type=int, default=12)
    parser.add_argument("--verification-turns", type=int, default=40)
    parser.add_argument("--verification-seconds", type=float, default=300)
    parser.add_argument("--model-calls", type=int, default=60, help="Shared Diagnosis + Verifier + Judge + Repair model call limit")
    parser.add_argument("--model-output-tokens", type=int, default=240_000)
    add_repair_arguments(parser)
    args = parser.parse_args(argv)
    validate_repair_arguments(parser, args)
    directory = args.run_dir or root / ".anthill/ctbench" / uuid4().hex
    try:
        directory.mkdir(parents=True, exist_ok=False)
        return asyncio.run(run(args, directory))
    except Exception as exc:
        print(f"CTBench run failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
