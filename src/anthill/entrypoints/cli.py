r"""CLI：解析参数、校验输入、调用应用、展示结果。

**不做的事**

- 不判断 RCA 语义、不读设备、不计算 Claim 真值、不写证据账本；
- 不按 CLI 参数直接授予设备读取权限（授权由 Host 在运行时清单内核定）；
- 不用模型输出拼最终答案（`rendered_answer` 由 Presenter 生成）。

 ``diagnose`` 默认只预览：把将要提交的 `StartDiagnosisCommand` 与任务解释结果
打印成 JSON，不连接任何 Engine。加 ``--execute`` 才真正调用 `DiagnosisApplication.start()`。

 执行模式默认初始化 Case。使用 ``--live-agents`` 启动开放式诊断与验证委派。

 启用模型时，Application 用独立的结构化调用补充确定性解释仍缺少的任务信息。
模型返回候选，Host 核定任务与授权。

 诊断时 ``--case-id`` 指定新 Case，恢复诊断使用 ``resume --case-id``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import uuid4

from anthill.case.application import VerificationCaseApplication
from anthill.case.commands import StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.contracts.errors import DomainError
from anthill.entrypoints.bootstrap import build_application
from anthill.entrypoints.input import (
    ScenarioInput,
    interpret_scenario,
    read_scenario,
    scenario_gaps,
)
from anthill.entrypoints.pipeline import diagnosis_enabled, load_pipeline_config
from anthill.entrypoints.replay import export_replay
from anthill.host.structured import CASE_MODEL_CALL_LIMIT
from anthill.infrastructure.agent_trajectory import export_agent_trajectory
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.infrastructure.topology_export import export_topology


def build_parser() -> argparse.ArgumentParser:
    r"""构造命令行解析器（标准库 argparse，不额外引入 CLI 框架）。"""
    parser = argparse.ArgumentParser(
        prog="anthill",
        description="Anthill diagnosis CLI",
        epilog="Pass pipeline options directly, e.g. anthill --input scenario.json --execute.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", help="Show Python and installed package versions")

    diagnose = commands.add_parser("diagnose", help="Start or preview an RCA Case")
    diagnose.add_argument("--input", type=Path, required=True, help="Scenario JSON path")
    diagnose.add_argument(
        "--live-agents", action="store_true",
        help="Run the registered capabilities through Host (requires --state-db)",
    )
    diagnose.add_argument("--model", help="Override the configured role model for --live-agents")
    diagnose.add_argument(
        "--llm-call-limit", type=int, choices=(28, CASE_MODEL_CALL_LIMIT),
        help=f"Case-wide model call budget for live diagnosis (default: {CASE_MODEL_CALL_LIMIT})",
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
        "--case-id",
        default=None,
        help="Case ID for a new diagnosis",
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
        "--topology-show", action="store_true",
        help="Export committed topology as JSON/SVG (requires --execute and --state-db)",
    )
    diagnose.add_argument(
        "--graph-dir", type=Path,
        help="Output directory for terminal graphs (default: state DB directory)",
    )
    resume = commands.add_parser("resume", help="Recover a persisted Case")
    resume.add_argument("--case-id", required=True)
    resume.add_argument("--state-db", type=Path, required=True)
    resume.add_argument("--dotenv", type=Path, default=Path(".env"))
    recovery = resume.add_mutually_exclusive_group(required=True)
    recovery.add_argument(
        "--diagnosis", action="store_true", help="Export a diagnosis checkpoint and audit trace"
    )
    recovery.add_argument(
        "--execute", action="store_true",
        help="Resume Host execution from a persisted running Case",
    )
    recovery.add_argument(
        "--export-graphs", action="store_true",
        help="Render cognition and execution graphs from the persisted terminal checkpoint",
    )
    resume.add_argument("--graph-dir", type=Path, help="Output directory for --export-graphs")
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


def _preview(command: StartDiagnosisCommand, draft, gaps) -> str:
    r"""预览输出：命令 + 确定性解释 + 缺口，不连接任何 Engine。

    预览里没有生效策略 $\pi$，因为它只能在连接实验、取得可信节点清单后核定。
    这里显式标出 PENDING，避免把“用户希望”误读成“已授权”。

    Args:
        command: 将要提交的启动请求。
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
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _diagnose(args: argparse.Namespace) -> int:
    r"""预览或执行一次诊断启动。"""
    scenario = read_scenario(args.input)
    if not args.execute:
        command = _command_from_args(args, scenario)
        draft = interpret_scenario(scenario)
        print(_preview(command, draft, scenario_gaps(scenario, draft)))
        return 0

    config = load_pipeline_config(args.dotenv)
    if not diagnosis_enabled(config):
        print("Anthill diagnosis is disabled.")
        return 0

    command = _command_from_args(args, scenario)
    app = build_application(
        dotenv_path=args.dotenv, state_db=args.state_db,
        live_agents=args.live_agents, model=args.model, llm_call_limit=args.llm_call_limit,
    )
    outcome = await app.start(command)
    if args.state_db and (outcome.diagnosis_result is not None or any(
        event.get("kind") in {"finished", "stopped"}
        for event in outcome.diagnosis_trace
    )):
        await asyncio.to_thread(_export_graphs, args, outcome.case_id)
        await asyncio.to_thread(
            export_replay, config, args.state_db, outcome.case_id,
            args.graph_dir or args.state_db.parent,
        )
    print(outcome.model_dump_json(indent=2))
    if args.topology_show:
        for artifact in await asyncio.to_thread(
            export_topology, args.state_db, outcome.case_id, args.graph_dir or args.state_db.parent,
        ):
            print(f"topology_pool_{artifact.suffix[1:]}={artifact.resolve()}", file=sys.stderr)
    return 2 if outcome.status is CaseStatus.FAILED else 0


def _export_graphs(args: argparse.Namespace, case_id: str) -> bool:
    directory = args.graph_dir or args.state_db.parent
    try:
        from anthill.infrastructure.diagnosis_graph_export import export_graphs
        errors = export_graphs(args.state_db, case_id, directory)
        store = SQLiteDomainStore(args.state_db, read_only=True)
        with store.transaction(write=False) as tx:
            events = tx.diagnosis_events(case_id)
        export_agent_trajectory(directory, case_id, events)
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
    store = SQLiteDomainStore(args.state_db, read_only=not args.execute)
    if args.execute:
        with store.transaction(write=False) as tx:
            running = tx.get(args.case_id).status is CaseStatus.RUNNING
        if running:
            app = build_application(
                dotenv_path=args.dotenv, state_db=args.state_db, live_agents=True,
            )
        else:
            app = VerificationCaseApplication(environment=None, domain_store=store)
        snapshot = await app.recover_diagnosis(args.case_id)
        if snapshot.get("termination"):
            await asyncio.to_thread(
                export_replay, load_pipeline_config(args.dotenv), args.state_db,
                args.case_id, args.graph_dir or args.state_db.parent,
            )
    else:
        snapshot = await asyncio.to_thread(recover_diagnosis_trace, store, args.case_id)
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return 0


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
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return _doctor()
    if args.command == "diagnose" and args.topology_show and not (args.execute and args.state_db):
        parser.error("--topology-show requires --execute and --state-db")
    try:
        handlers = {"diagnose": _diagnose, "resume": _resume}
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
