r"""CLI：解析参数、校验输入、调用应用、展示结果。

**不做的事**

- 不判断 RCA 语义、不读设备、不计算 Claim 真值、不写证据账本；
- 不按 CLI 参数直接授予设备读取权限（授权由 Host 在运行时清单内核定）；
- 不用模型输出拼最终答案（`rendered_answer` 由 Presenter 生成）。

 ``diagnose`` 默认只预览：把将要提交的 `StartDiagnosisCommand` 与任务解释结果
打印成 JSON，不连接任何 Engine。加 ``--execute`` 才真正调用 `DiagnosisApplication.start()`。

 ``--plan`` 是可选的 **L3 开发测试入口**：给了它会额外跑一次 Verification Agent，
不给也能启动——那种情况下只完成“解释 → 核定 → 建范围”，这是 Symptom-Driven RCA
的正常起点。

 ``--scoping-agent module:factory`` 注入自然语言兜底实现。确定性解释处理不了的部分
（缺症状、对象绑定不上、格式缺字段等）由该 Agent 补齐；它只返回候选，
授权仍由 Host 核定。

 诊断时 ``--case-id`` 指定新 Case。仅修复时可用它选择历史 Case，恢复诊断使用
 ``resume --case-id``。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import uuid4

from anthill.case.diagnosis_graph_export import export_graphs
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.discovery_recovery import recover_discovery
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import DomainError
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import CASE_MODEL_CALL_LIMIT, StructuredModel
from anthill.diagnosis.scoping import ScopingAgent
from anthill.entrypoints.bootstrap import build_application, build_repair_model
from anthill.entrypoints.input import (
    ScenarioInput,
    interpret_scenario,
    read_scenario,
    read_verification_plans,
    scenario_gaps,
)
from anthill.entrypoints.pipeline import (
    configured_repair_task,
    load_pipeline_config,
    pipeline_stages,
)
from anthill.network.cli_policy import CommandSafetyPolicy
from anthill.network.environment import LabEnvironment
from anthill.repair.contracts import RepairTask
from anthill.repair.workflow import RepairAudit, read_repair_run, run_repair


def build_parser() -> argparse.ArgumentParser:
    r"""构造命令行解析器（标准库 argparse，不额外引入 CLI 框架）。"""
    parser = argparse.ArgumentParser(
        prog="anthill",
        description="Anthill diagnosis and repair CLI",
        epilog="Pass pipeline options directly, e.g. anthill --input scenario.json --execute.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", help="Show Python and installed package versions")

    diagnose = commands.add_parser("diagnose", help="Start or preview an RCA Case")
    diagnose.add_argument("--input", type=Path, required=True, help="Scenario JSON path")
    agents = diagnose.add_mutually_exclusive_group()
    agents.add_argument(
        "--plan",
        type=Path,
        default=None,
        help=(
            "Optional development-only verification plan JSON. "
            "Use --live-agents for model-backed diagnosis or omit both to initialize only"
        ),
    )
    agents.add_argument(
        "--live-agents", action="store_true",
        help="Run the model-backed supervisor, scoping and verifier (requires --state-db)",
    )
    diagnose.add_argument(
        "--no-initial-scoping", action="store_true",
        help="Skip the bounded pre-diagnosis model investigation in live agent mode",
    )
    diagnose.add_argument("--model", help="Override the configured role model for --live-agents")
    diagnose.add_argument(
        "--llm-call-limit", type=int, choices=(28, CASE_MODEL_CALL_LIMIT),
        help=f"Case-wide model call budget for live diagnosis (default: {CASE_MODEL_CALL_LIMIT})",
    )
    diagnose.add_argument(
        "--strict-single-action", action="store_true",
        help="Reject all multi-call GDA/HVA responses for single-action ablation",
    )
    diagnose.add_argument(
        "--request-device",
        action="append",
        default=[],
        dest="requested_read_devices",
        help="Restrict read access to these devices (repeatable); default: the lab Host policy",
    )
    diagnose.add_argument(
        "--exclude-fault-target",
        action="append",
        default=[],
        help="Device that may be read but must not be blamed as a fault target",
    )
    diagnose.add_argument(
        "--protocol-domain",
        action="append",
        default=[],
        help=(
            "Protocol domain the operator wants investigated first (e.g. bgp); this is "
            "a direction, not authorization or evidence, and still goes through scope review"
        ),
    )
    diagnose.add_argument(
        "--scoping-agent",
        default=None,
        metavar="MODULE:FACTORY",
        help=(
            "Import path of a factory returning a ScopingAgent; it fills the natural-language "
            "gaps the deterministic interpreter leaves"
        ),
    )
    diagnose.add_argument(
        "--case-id",
        default=None,
        help="Case ID for a new diagnosis or to select a Case in repair-only mode",
    )
    diagnose.add_argument(
        "--dotenv",
        type=Path,
        default=Path(".env"),
        help="Path to the .env file read at startup (default: ./.env)",
    )
    diagnose.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help="SQLite file for persisted domain state (used with --execute)",
    )
    diagnose.add_argument(
        "--execute",
        action="store_true",
        help="Actually invoke the wired Case application (otherwise preview only)",
    )
    diagnose.add_argument(
        "--historical-only", action="store_true", help="Use only archived evidence during repair",
    )
    diagnose.add_argument(
        "--graph-dir", type=Path,
        help="Output directory for terminal graphs (default: state DB directory)",
    )
    resume = commands.add_parser("resume", help="Recover a persisted Case")
    resume.add_argument("--case-id", required=True)
    resume.add_argument("--state-db", type=Path, required=True)
    resume.add_argument("--dotenv", type=Path, default=Path(".env"))
    recovery = resume.add_mutually_exclusive_group()
    recovery.add_argument(
        "--diagnosis", action="store_true", help="Export a diagnosis checkpoint and audit trace"
    )
    recovery.add_argument(
        "--execute", action="store_true", help="Continue open needs against the original lab"
    )
    recovery.add_argument(
        "--project-diagnosis", action="store_true",
        help="Recompute current diagnosis locally from committed materials",
    )
    recovery.add_argument(
        "--export-graphs", action="store_true",
        help="Render both graphs from the historical terminal checkpoint, locally",
    )
    resume.add_argument("--graph-dir", type=Path, help="Output directory for --export-graphs")
    resume.add_argument("--config-epoch", help="Current Host-attested configuration epoch")
    resume.add_argument("--state-epoch", help="Current Host-attested state epoch")
    repair = commands.add_parser("repair", help="Propose advisory repair from a completed Case")
    repair.add_argument("--state-db", type=Path, required=True)
    repair_mode = repair.add_mutually_exclusive_group(required=True)
    repair_mode.add_argument("--case-id", help="Start a run from this completed diagnosis Case")
    repair_mode.add_argument("--run-id", help="Read the persisted trace of an existing Repair Run")
    repair.add_argument("--goal", help="Desired network behavior for a new repair run")
    repair.add_argument(
        "--change-device", action="append", default=[],
        help="Explicit device scope for proposed changes (repeatable, required for a new run)",
    )
    repair.add_argument(
        "--requirement", action="append", default=[],
        help="Known requirement for the candidate (repeatable)",
    )
    repair.add_argument("--dotenv", type=Path, default=Path(".env"))
    repair.add_argument("--model", help="Override the configured model for both repair roles")
    return parser


def _doctor() -> int:
    r"""打印 Python 与关键依赖版本，用于快速确认环境。"""
    print(f"Python: {sys.version.split()[0]}")
    for name in ("pydantic", "openai", "python-dotenv"):
        try:
            print(f"{name}: {version(name)}")
        except PackageNotFoundError:
            print(f"{name}: not installed")
    return 0


def _command_from_args(args: argparse.Namespace, scenario: ScenarioInput) -> StartDiagnosisCommand:
    r"""把命令行参数与场景 JSON 合并成启动请求。"""
    return StartDiagnosisCommand(
        case_id=args.case_id or f"case:{uuid4().hex}",
        scenario_id=scenario.scenario_id,
        question=scenario.task.question,
        requested_read_devices=set(args.requested_read_devices),
        excluded_fault_targets=set(args.exclude_fault_target),
        protocol_domains=frozenset(args.protocol_domain),
    )


def _load_scoping_agent(target: str) -> ScopingAgent:
    r"""按 ``module:factory`` 加载自然语言兜底实现。

    组合根不把具体模型写死在这里：谁实现 `ScopingAgent`，谁提供工厂。
    加载失败是输入错误，由 CLI 以退出码 2 报告，不静默降级。

    Args:
        target: ``module:factory`` 形式的目标；工厂无参数，返回 `ScopingAgent`。

    Returns:
        校验过接口形状的 Agent 实例。

    Raises:
        ValueError: 格式不对、模块/属性不存在，或返回值没有 `interpret`。
    """
    module_name, separator, attribute = target.partition(":")
    if not separator or not module_name.strip() or not attribute.strip():
        raise ValueError("--scoping-agent must look like 'module:factory'")
    module = importlib.import_module(module_name.strip())
    factory = getattr(module, attribute.strip(), None)
    if factory is None or not callable(factory):
        raise ValueError(f"--scoping-agent target {target!r} is not a callable factory")
    agent = factory()
    if not isinstance(agent, ScopingAgent):
        raise ValueError(f"--scoping-agent target {target!r} did not build a ScopingAgent")
    return agent


def _preview(command: StartDiagnosisCommand, plans, draft, gaps) -> str:
    r"""预览输出：命令 + 确定性解释 + 缺口，不连接任何 Engine。

    预览里没有生效策略 $\pi$，因为它只能在连接实验、取得可信节点清单后核定。
    这里显式标出 PENDING，避免把“用户希望”误读成“已授权”。

    Args:
        command: 将要提交的启动请求。
        plans: 可选的开发用验证提案。
        draft: 确定性解释结果（可能留下缺口）。
        gaps: 预览阶段能判定的缺口；执行时会连同节点清单一起重新判定。
    """
    payload: dict[str, object] = {
        "mode": "PREVIEW_ONLY",
        "command": command.model_dump(mode="json"),
        "interpretation": draft.model_dump(mode="json"),
        "interpretation_state": "DETERMINISTIC_ONLY",
        "gaps": [gap.value for gap in gaps],
        "effective_policy": "PENDING_HOST_RESOLUTION",
    }
    if gaps:
        payload["next_step"] = (
            "on --execute these gaps are handed to the configured scoping agent; "
            "without one, only a missing symptom blocks the task"
        )
    if plans:
        payload["verification_plan"] = [plan.model_dump(mode="json") for plan in plans]
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _diagnose(args: argparse.Namespace) -> int:
    r"""预览或执行一次诊断启动。"""
    scenario = read_scenario(args.input)
    if not args.execute:
        command = _command_from_args(args, scenario)
        plans = read_verification_plans(args.plan) if args.plan is not None else ()
        draft = interpret_scenario(scenario)
        print(_preview(command, plans, draft, scenario_gaps(scenario, draft)))
        return 0

    diagnose, repair = pipeline_stages(load_pipeline_config(args.dotenv))
    if not (diagnose or repair):
        print("Anthill diagnosis and repair are both disabled.")
        return 0

    # Initialization and scripted verification retain their existing development entry points.
    repair = repair and (not diagnose or args.live_agents)
    if repair and (args.state_db is None or scenario.repair is None):
        raise ValueError("Pipeline repair requires --state-db and scenario repair.change_devices")
    if not diagnose:
        result = await _pipeline_repair(args, scenario, args.case_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    command = _command_from_args(args, scenario)
    plans = read_verification_plans(args.plan) if args.plan is not None else ()
    agent = _load_scoping_agent(args.scoping_agent) if args.scoping_agent else None
    app = build_application(
        plans=plans, dotenv_path=args.dotenv, scoping_agent=agent, state_db=args.state_db,
        live_agents=args.live_agents, model=args.model, initial_scoping=not args.no_initial_scoping,
        llm_call_limit=args.llm_call_limit, first_action_batch=not args.strict_single_action,
    )
    outcome = await app.start(command)
    if args.state_db and any(
        event.get("kind") in {"diagnosis_stopped", "diagnosis_failed"}
        for event in outcome.diagnosis_trace
    ):
        await asyncio.to_thread(_export_graphs, args, outcome.case_id)
    if not repair:
        print(outcome.model_dump_json(indent=2))
        return 0
    if outcome.status is not CaseStatus.COMPLETED or outcome.diagnosis_result is None:
        print(outcome.model_dump_json(indent=2))
        raise ValueError("Repair requires a completed diagnosis RCA")
    result = await _pipeline_repair(args, scenario, outcome.case_id)
    payload = outcome.model_dump(mode="json")
    payload["repair"] = result
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


async def _pipeline_repair(args: argparse.Namespace, scenario: ScenarioInput, case_id: str | None):
    settings = scenario.repair
    assert settings is not None and args.state_db is not None
    task = configured_repair_task(
        args.state_db, case_id=case_id, question=scenario.task.question,
        change_devices=settings.change_devices, goal=settings.goal,
        known_requirements=settings.known_requirements,
    )
    return await _run_repair_task(args, task, device_reads=not args.historical_only)


def _export_graphs(args: argparse.Namespace, case_id: str) -> bool:
    directory = args.graph_dir or args.state_db.parent
    try:
        errors = export_graphs(args.state_db, case_id, directory)
    except OSError as exc:
        print(f"anthill: graph export: {exc}", file=sys.stderr)
        return False
    for name, error in errors.items():
        print(f"anthill: {name} export: {error}", file=sys.stderr)
    return not errors


async def _resume(args: argparse.Namespace) -> int:
    if not args.state_db.is_file():
        raise ValueError(f"state database does not exist: {args.state_db}")
    if args.export_graphs:
        success = await asyncio.to_thread(_export_graphs, args, args.case_id)
        return 0 if success else 2
    if args.project_diagnosis:
        app = build_application(
            dotenv_path=args.dotenv, state_db=args.state_db, recovery_only=True,
        )
        snapshot = await app.recover_diagnosis(
            args.case_id, current_epochs=ContextEpochs(
                config_epoch=args.config_epoch, state_epoch=args.state_epoch,
            ),
        )
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0
    if args.diagnosis:
        store = SQLiteDomainStore(args.state_db)
        snapshot = await asyncio.to_thread(recover_diagnosis_trace, store, args.case_id)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0
    if args.execute:
        app = build_application(dotenv_path=args.dotenv, state_db=args.state_db)
        result = await app.resume_discovery(args.case_id)
    else:
        store = SQLiteDomainStore(args.state_db)
        result = await asyncio.to_thread(recover_discovery, store, args.case_id)
    print(result.model_dump_json(indent=2))
    return 0


async def _repair(args: argparse.Namespace) -> int:
    if not args.state_db.is_file():
        raise ValueError(f"state database does not exist: {args.state_db}")
    if args.run_id is not None:
        if args.goal is not None or args.change_device or args.requirement or args.model:
            raise ValueError("--run-id reads an existing run and takes no new-run inputs")
        result = read_repair_run(SQLiteDomainStore(args.state_db, read_only=True), args.run_id)
    else:
        if not args.goal or not args.change_device:
            raise ValueError("new repair runs require --goal and at least one --change-device")
        task = RepairTask(
            case_id=args.case_id, goal=args.goal, change_devices=frozenset(args.change_device),
            known_requirements=tuple(args.requirement),
        )
        result = await _run_repair_task(args, task)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


async def _run_repair_task(
    args: argparse.Namespace, task: RepairTask, *, device_reads: bool = False,
):
    factory, allow_raw = build_repair_model(args.dotenv, args.model)

    def announce(audit: RepairAudit, roles: AgentRoleRegistry) -> StructuredModel:
        print(f"repair_run_id={audit.run_id}", file=sys.stderr, flush=True)
        return factory(audit, roles)

    async def connect_reader():
        return await LabEnvironment.from_env(dotenv_path=args.dotenv).connect()

    return await run_repair(
        SQLiteDomainStore(args.state_db), task, announce, allow_raw_output=allow_raw,
        connect_reader=connect_reader if device_reads else None,
        read_commands=CommandSafetyPolicy.safe_examples() if device_reads else (),
    )


def main(argv: list[str] | None = None) -> int:
    r"""CLI 入口；``asyncio.run`` 只在此边界调用一次。

    Args:
        argv: 参数列表；``None`` 表示读取 ``sys.argv[1:]``。

    Returns:
        进程退出码：0 成功，2 输入/配置/领域错误，130 中断。
    """
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0].startswith("--") and argv[0] != "--help":
        # Pipeline options may be used directly without selecting the legacy entry point.
        argv = ["diagnose", *argv]
    args = build_parser().parse_args(argv)
    if args.command == "doctor":
        return _doctor()
    try:
        handlers = {"diagnose": _diagnose, "resume": _resume, "repair": _repair}
        return asyncio.run(handlers[args.command](args))
    except KeyboardInterrupt:
        print("anthill: interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, DomainError, SQLiteError) as exc:
        # ValueError 覆盖 JSON 校验失败与 LabConfigurationError（配置/Engine 不可用）。
        print(f"anthill: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
