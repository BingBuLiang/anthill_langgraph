r"""CLI：解析参数、校验输入、调用应用、展示结果。

**不做的事**

- 不判断 RCA 语义、不读设备、不计算 Claim 真值、不写证据账本；
- 不按 CLI 参数直接授予设备读取权限（授权由 Host 在运行时清单内核定）；
- 不用模型输出拼最终答案（`rendered_answer` 由 Presenter 生成）。

 ``diagnose`` 默认只预览：把将要提交的 `StartDiagnosisCommand` 打印成 JSON，
不连接任何 Engine。加 ``--execute`` 才真正调用 `DiagnosisApplication.start()`。

 ``--case-id`` 只为**新 Case**指定标识，不表示恢复历史 Case；恢复应实现独立的
 ``resume --case-id``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import uuid4

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.errors import DomainError
from anthill.entrypoints.bootstrap import build_application
from anthill.entrypoints.input import read_scenario, read_verification_plans


def build_parser() -> argparse.ArgumentParser:
    r"""构造命令行解析器（标准库 argparse，不额外引入 CLI 框架）。"""
    parser = argparse.ArgumentParser(prog="anthill", description="anthill RCA CLI")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", help="Show Python and installed package versions")

    diagnose = commands.add_parser("diagnose", help="Start or preview an RCA Case")
    diagnose.add_argument("--input", type=Path, required=True, help="Scenario JSON path")
    diagnose.add_argument(
        "--plan",
        type=Path,
        default=None,
        help="Verification plan JSON (required with --execute)",
    )
    diagnose.add_argument(
        "--request-device",
        action="append",
        required=True,
        dest="requested_read_devices",
        help="Device requested for read-only investigation; Host validates authorization",
    )
    diagnose.add_argument(
        "--scope-seed", action="append", default=[], help="Initial investigation seed (repeatable)"
    )
    diagnose.add_argument(
        "--exclude-fault-target",
        action="append",
        default=[],
        help="Device that may be read but must not be blamed as a fault target",
    )
    diagnose.add_argument(
        "--case-id",
        default=None,
        help="Optional explicit ID for a NEW Case (not for resuming a Case)",
    )
    diagnose.add_argument(
        "--dotenv",
        type=Path,
        default=Path(".env"),
        help="Path to the .env file read at startup (default: ./.env)",
    )
    diagnose.add_argument(
        "--execute",
        action="store_true",
        help="Actually invoke the wired Case application (otherwise preview only)",
    )
    return parser


def _doctor() -> int:
    r"""打印 Python 与关键依赖版本，用于快速确认环境。"""
    print(f"Python: {sys.version.split()[0]}")
    for name in ("pydantic", "langgraph", "python-dotenv"):
        try:
            print(f"{name}: {version(name)}")
        except PackageNotFoundError:
            print(f"{name}: not installed")
    return 0


def _command_from_args(args: argparse.Namespace) -> StartDiagnosisCommand:
    r"""把命令行参数与场景 JSON 合并成启动请求。"""
    scenario = read_scenario(args.input)
    return StartDiagnosisCommand(
        case_id=args.case_id or f"case:{uuid4().hex}",
        scenario_id=scenario.scenario_id,
        question=scenario.task.question,
        scope_seeds=args.scope_seed,
        requested_read_devices=set(args.requested_read_devices),
        excluded_fault_targets=set(args.exclude_fault_target),
    )


def _preview(command: StartDiagnosisCommand, plans) -> str:
    r"""预览输出：命令 + 将要提交的提案，不连接任何 Engine。"""
    payload: dict[str, object] = {
        "mode": "PREVIEW_ONLY",
        "command": command.model_dump(mode="json"),
    }
    if plans:
        payload["verification_plan"] = [plan.model_dump(mode="json") for plan in plans]
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _diagnose(args: argparse.Namespace) -> int:
    r"""预览或执行一次诊断启动。"""
    command = _command_from_args(args)
    plans = read_verification_plans(args.plan) if args.plan is not None else ()
    if not args.execute:
        print(_preview(command, plans))
        return 0
    if not plans:
        print("anthill: --plan is required with --execute", file=sys.stderr)
        return 2

    app = build_application(plans=plans, dotenv_path=args.dotenv)
    outcome = await app.start(command)
    print(outcome.model_dump_json(indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    r"""CLI 入口；``asyncio.run`` 只在此边界调用一次。

    Args:
        argv: 参数列表；``None`` 表示读取 ``sys.argv[1:]``。

    Returns:
        进程退出码：0 成功，2 输入/配置/领域错误，130 中断。
    """
    args = build_parser().parse_args(argv)
    if args.command == "doctor":
        return _doctor()
    try:
        return asyncio.run(_diagnose(args))
    except KeyboardInterrupt:
        print("anthill: interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, DomainError) as exc:
        # ValueError 覆盖 JSON 校验失败与 LabConfigurationError（配置/Engine 不可用）。
        print(f"anthill: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
