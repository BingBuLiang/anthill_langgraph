#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
按故障场景（题目）批量把不同配置还原到同一个 GNS3 项目的对应节点。

适用场景:
  - 拓扑只需还原一次，不同故障情况使用不同的整套设备配置（cfg 目录/zip/回显数据）
  - 逐题切换配置：可选在导入每个场景前先导入基线配置重置设备，避免故障配置互相残留

场景来源（至少指定一种）:
  --scenarios-dir DIR   自动发现 DIR 下的子目录/zip 作为场景
                        例如 fi_output/（Q1/、Q2/...）、done_zipz_new/（各题目录与 zip）
  --scenario NAME=PATH  显式指定场景，可重复；NAME 用于展示与日志
  --only a,b            只处理名称匹配的场景（精确匹配优先，无同名时按子串匹配）

配置来源（PATH）可以直接复用 restore_configs.collect_configs:
  - .cfg 目录（递归）或 .cfg 扁平 ZIP
  - 回显数据目录（replay 结构 <设备>/display_current-configuration.txt 或扁平
    <设备>.txt），以及 JSON 回显目录，自动解析为 .cfg
  - 若目录内同时有 .cfg 与回显文件，优先使用 .cfg

用法:
    # 逐题应用（每题前先用基线配置重置；结束每个场景后等待 60 秒收敛）
    python restore_fault_configs.py --project-name restored_bank22 \\
        --scenarios-dir fi_output --baseline net_22nodes/config_files \\
        --start --settle-wait 60

    # 只应用指定几题
    python restore_fault_configs.py --project-name restored_bank22 \\
        --scenario Q1=fi_output/Q1 --scenario Q3=fi_output/Q3 --start

    # 自动发现时用 --only 过滤（如 done_zipz_new 同时含 bank22 与 network_3 两套题）
    python restore_fault_configs.py --project-name <项目> \\
        --scenarios-dir done_zipz_new --only bank22 --baseline <基准cfg> --start

    # 先预检匹配情况（不启动节点、不上传配置）
    python restore_fault_configs.py --project-name restored_bank22 \\
        --scenarios-dir fi_output --dry-run

    # 场景本身是回显目录也可以（回显会先解析为 cfg）
    python restore_fault_configs.py --project-name restored_bank22 \\
        --scenario Q1=echo_Q1_dir --start

退出码:
    0  全部场景导入完成
    1  参数/配置收集/登录/项目错误
    2  至少一个场景失败（配置读取、无匹配、基线导入或场景导入失败）
    3  目标节点未启动（未加 --start）或启动等待失败
    130 用户中断
"""

import argparse
import os
import re
import sys
import time
import zipfile
from collections import Counter

from restore_topology import (
    GNS3Client,
    RestoreError,
    info,
    ok,
    warn,
    err,
    DEFAULT_HOST,
    DEFAULT_API_PORT,
    DEFAULT_APP_PORT,
    DEFAULT_USERNAME,
    DEFAULT_PASSWORD,
)
from restore_configs import (
    collect_configs,
    match_configs_to_nodes,
    build_flat_zip,
    ensure_nodes_running,
    import_configs,
    print_import_summary,
    resolve_project,
)


# ---------------------------------------------------------------------------
# 场景发现
# ---------------------------------------------------------------------------

def _natural_key(text: str):
    parts = re.split(r"(\d+)", text)
    return [(0, int(p)) if p.isdigit() else (1, p.lower()) for p in parts]


def _is_echo_filename(filename: str) -> bool:
    norm = filename.lower().replace("-", "_").replace(" ", "_")
    return norm.startswith("display_current_configuration") and norm.endswith((".txt", ".log", ".text"))


def _is_json_echo_file(full_path: str) -> bool:
    try:
        if os.path.getsize(full_path) > 50 * 1024 * 1024:
            return False
        with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return False
    low = text.lower()
    return "display current-configuration" in low or "display_current_configuration" in low


def _looks_like_scenario_dir(path: str) -> bool:
    """判断目录是否像一个场景（含 .cfg / 命名回显文件 / JSON 回显 / 扁平回显文本）。"""
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
        for fn in files:
            low = fn.lower()
            if low.endswith(".cfg"):
                return True
            if _is_echo_filename(fn):
                return True
            full = os.path.join(root, fn)
            if low.endswith(".json") and _is_json_echo_file(full):
                return True
            if low.endswith((".txt", ".log")):
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        head = f.read(8192)
                except OSError:
                    continue
                if "sysname " in head.lower() or "hostname " in head.lower() \
                        or "!software version" in head.lower():
                    return True
    return False


def _zip_has_cfg(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                norm = name.replace("\\", "/")
                if norm.endswith("/") or "__MACOSX" in norm.split("/"):
                    continue
                if norm.rsplit("/", 1)[-1].lower().endswith(".cfg"):
                    return True
    except (zipfile.BadZipFile, OSError):
        return False
    return False


def discover_scenarios(scenarios_dir: str):
    """自动发现 scenarios_dir 下的场景目录/zip，按自然序返回 [(name, path)]。"""
    if not os.path.isdir(scenarios_dir):
        raise RestoreError(f"场景根目录不存在: {scenarios_dir}")

    scenarios = []
    for entry in sorted(os.listdir(scenarios_dir), key=_natural_key):
        if entry.startswith(".") or entry == "__MACOSX":
            continue
        full = os.path.join(scenarios_dir, entry)
        if os.path.isdir(full):
            if _looks_like_scenario_dir(full):
                scenarios.append((entry, full))
        elif os.path.isfile(full) and entry.lower().endswith(".zip"):
            if _zip_has_cfg(full):
                scenarios.append((entry, full))

    if not scenarios and _looks_like_scenario_dir(scenarios_dir):
        # 场景根目录本身就是单个场景
        name = os.path.basename(os.path.normpath(scenarios_dir)) or "scenario"
        scenarios.append((name, scenarios_dir))
    return scenarios


def parse_scenario_specs(specs):
    result = []
    for spec in specs or []:
        if "=" not in spec:
            raise RestoreError(f"--scenario 需要 NAME=PATH 格式: {spec}")
        name, path = spec.split("=", 1)
        name, path = name.strip(), path.strip()
        if not name or not path:
            raise RestoreError(f"--scenario 的 NAME 与 PATH 均不能为空: {spec}")
        if not os.path.exists(path):
            raise RestoreError(f"场景 '{name}' 的路径不存在: {path}")
        result.append((name, path))
    return result


def filter_scenarios(scenarios, only: str):
    tokens = [t.strip() for t in (only or "").split(",") if t.strip()]
    if not tokens:
        return scenarios
    selected = set()
    for token in tokens:
        low = token.lower()
        exact = {name for name, _ in scenarios if name.lower() == low}
        if exact:
            selected.update(exact)
        else:
            selected.update(
                name for name, _ in scenarios if low in name.lower()
            )
    return [(name, path) for name, path in scenarios if name in selected]


def _node_by_name(nodes):
    return {
        n["name"]: n
        for n in nodes
        if isinstance(n, dict) and n.get("name") and n.get("node_id")
    }


def _print_match_warnings(scenario_name: str, matched, extra, missing, total_nodes: int):
    info(f"场景 {scenario_name}: 匹配节点 {len(matched)}/{total_nodes} 个")
    if extra:
        msg = f"以下 {len(extra)} 个配置在项目中没有同名节点，将被跳过: {', '.join(extra[:15])}"
        if len(extra) > 15:
            msg += f" ... 等共 {len(extra)} 个"
        warn(msg)
    if missing:
        msg = f"以下 {len(missing)} 个节点没有对应配置，将保持当前（或基线）配置: {', '.join(missing[:15])}"
        if len(missing) > 15:
            msg += f" ... 等共 {len(missing)} 个"
        warn(msg)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="按故障场景（题目）批量把不同配置还原到同一个 GNS3 项目（支持 cfg/zip/回显数据）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--scenario", action="append", default=[], metavar="NAME=PATH",
                        help="显式指定场景，可重复：NAME=PATH（PATH 可为目录、zip 或回显目录）")
    parser.add_argument("--scenarios-dir", default=None,
                        help="自动发现场景的根目录（每个子目录/zip 视为一个场景）")
    parser.add_argument("--only", default=None,
                        help="仅处理名称匹配的场景，逗号分隔（优先精确匹配，无同名时按子串匹配）")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--project-name", help="目标 GNS3 项目名称")
    group.add_argument("--project-id", help="目标 GNS3 项目 UUID")
    parser.add_argument("--host", default=DEFAULT_HOST, help="GNS3 服务器地址")
    parser.add_argument("--api-port", type=int, default=DEFAULT_API_PORT,
                        help="GNS3 API 端口（默认 3080）")
    parser.add_argument("--app-port", type=int, default=DEFAULT_APP_PORT,
                        help="旧平台自定义应用端口（默认不启用、不访问 8000；仅服务器另有 /application 配置后端时指定）")
    parser.add_argument("--username", default=DEFAULT_USERNAME,
                        help="GNS3 登录/配置接口用户名（默认取环境变量 GNS3_USERNAME，未设置时为 admin）")
    parser.add_argument("--password", default=DEFAULT_PASSWORD,
                        help="GNS3 登录/配置接口密码（默认取环境变量 GNS3_PASSWORD，未设置时为 admin）")
    parser.add_argument("--baseline", default=None,
                        help="基线配置来源（目录/zip/回显）；每个场景导入前先导入它重置设备（避免配置残留）")
    parser.add_argument("--allow-truncated-echo", action="store_true",
                        help="回显数据没有 return 结尾（可能被截断）时仍保留（默认跳过）")
    parser.add_argument("--start", action="store_true",
                        help="目标节点未启动时自动启动并等待全部 started")
    parser.add_argument("--start-timeout", type=int, default=600,
                        help="等待节点启动完成的超时时间（秒）")
    parser.add_argument("--pre-import-wait", type=int, default=10,
                        help="节点全部 started 后、首次导入前的等待秒数")
    parser.add_argument("--timeout", type=int, default=600,
                        help="单次配置导入的进度轮询超时时间（秒）")
    parser.add_argument("--interval", type=int, default=2, help="进度轮询间隔（秒）")
    parser.add_argument("--retries", type=int, default=3,
                        help="单次导入失败(progress=-1)或上传失败时的最大尝试次数")
    parser.add_argument("--settle-wait", type=int, default=0,
                        help="每次场景配置导入完成后的额外等待秒数（等待协议/业务收敛）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只读取项目节点并检查每个场景的匹配情况，不启动节点、不上传配置")
    parser.add_argument("--keep-going", action="store_true",
                        help="单个场景失败后继续处理后续场景（默认遇到失败即停止）")
    args = parser.parse_args()

    # 1) 收集场景列表
    try:
        scenarios = parse_scenario_specs(args.scenario)
        if args.scenarios_dir:
            discovered = discover_scenarios(args.scenarios_dir)
            existing = {name for name, _ in scenarios}
            for name, path in discovered:
                if name in existing:
                    raise RestoreError(f"场景名重复: '{name}'（--scenario 与 --scenarios-dir 自动发现重名）")
                scenarios.append((name, path))
        if not scenarios:
            raise RestoreError(
                "未发现任何故障场景：请用 --scenarios-dir 指定场景根目录，或 --scenario NAME=PATH 显式指定"
            )
        names = [name for name, _ in scenarios]
        if len(set(names)) != len(names):
            raise RestoreError("场景名重复，请用不同 NAME 区分: " + ", ".join(names))
        if args.only:
            before = len(scenarios)
            scenarios = filter_scenarios(scenarios, args.only)
            if not scenarios:
                raise RestoreError(
                    f"--only '{args.only}' 没有匹配到任何场景；可用场景: " + ", ".join(names)
                )
            info(f"--only 过滤: {before} -> {len(scenarios)} 个场景")
        info(f"发现 {len(scenarios)} 个故障场景: " + ", ".join(n for n, _ in scenarios))
    except RestoreError as exc:
        err(str(exc))
        return 1

    # 2) 连接并定位项目
    client = GNS3Client(args.host, args.api_port, args.app_port, args.username, args.password)
    cfg_desc = client.api_base
    if client.app_base != client.api_base:
        cfg_desc += f"（配置接口 {client.app_base}）"
    info(f"目标服务器: {cfg_desc}，用户: {client.username}")
    if not client.login():
        if client.login_rejected:
            err(f"GNS3 登录失败: {client.login_error}。")
            err("请通过 --username/--password 或环境变量 GNS3_USERNAME/GNS3_PASSWORD 提供正确的账号密码。")
            return 1
        if client.login_error.startswith("登录请求失败"):
            err(f"无法连接 GNS3 服务器: {client.login_error}")
            err("请检查 --host / --api-port 以及网络连通性。")
            return 1
        warn(f"GNS3 登录未成功（{client.login_error}），将使用 Basic 认证继续尝试")

    try:
        project_id, resolved_name = resolve_project(client, args.project_id, args.project_name)
        ok(f"目标项目: {resolved_name or '(未知名称)'} (project_id={project_id})")
        nodes = client.get_nodes(project_id)
    except RestoreError as exc:
        err(str(exc))
        return 1
    if not nodes:
        err("目标项目中没有节点，请先还原拓扑")
        return 1
    node_by_name = _node_by_name(nodes)
    if not node_by_name:
        err("目标项目中节点缺少 name/node_id，无法匹配配置")
        return 1
    info(f"项目节点 {len(node_by_name)} 个")

    # 3) 基线配置（可选，每个场景前重置用）
    baseline_zip = None
    baseline_matched_names = []
    if args.baseline:
        try:
            base_entries = collect_configs(args.baseline, allow_truncated_echo=args.allow_truncated_echo)
        except RestoreError as exc:
            err(f"基线配置读取失败: {exc}")
            return 1
        _, baseline_matched_names, base_extra, base_missing = match_configs_to_nodes(base_entries, nodes)
        _print_match_warnings("(基线)", baseline_matched_names, base_extra, base_missing, len(node_by_name))
        if not baseline_matched_names:
            err("基线配置没有任何项能与项目节点匹配，请检查 --baseline 与目标项目是否对应")
            return 1
        baseline_zip = build_flat_zip({n: base_entries[n] for n in baseline_matched_names})
        info(f"基线配置已准备: {len(baseline_matched_names)} 个设备，{len(baseline_zip)} 字节")

    # 4) 逐场景执行
    results = []
    had_node_failure = False
    pre_wait_done = False
    stop_reason = ""

    for idx, (scenario_name, scenario_path) in enumerate(scenarios, 1):
        info("")
        info(f"===== 场景 {idx}/{len(scenarios)}: {scenario_name} =====")
        info(f"配置来源: {scenario_path}")
        result = {
            "name": scenario_name, "path": scenario_path, "status": "UNKNOWN",
            "matched": 0, "extra": [], "missing": [],
        }
        results.append(result)

        try:
            entries = collect_configs(scenario_path, allow_truncated_echo=args.allow_truncated_echo)
        except RestoreError as exc:
            err(f"场景 {scenario_name} 配置读取失败: {exc}")
            result["status"] = "CONFIG_ERROR"
            if not args.keep_going:
                stop_reason = "config_error"
                break
            continue

        _, matched_names, extra_names, missing_names = match_configs_to_nodes(entries, nodes)
        result.update(matched=len(matched_names), extra=extra_names, missing=missing_names)
        _print_match_warnings(scenario_name, matched_names, extra_names, missing_names, len(node_by_name))

        if not matched_names:
            err(f"场景 {scenario_name}: 没有任何配置能与项目节点匹配，请确认配置命名与目标项目是否对应")
            result["status"] = "NO_MATCH"
            if not args.keep_going:
                stop_reason = "no_match"
                break
            continue

        if args.dry_run:
            target_nodes = [node_by_name[n] for n in matched_names]
            counter = Counter(n.get("status", "unknown") for n in target_nodes)
            info("dry-run 目标节点当前状态: " + ", ".join(f"{k} {v}" for k, v in sorted(counter.items())))
            info("待导入设备: " + ", ".join(matched_names[:20])
                 + (" ..." if len(matched_names) > 20 else ""))
            result["status"] = "READY"
            continue

        scenario_zip = build_flat_zip({n: entries[n] for n in matched_names})

        # 确保场景节点（以及基线涉及节点）处于 started
        ensure_names = set(matched_names)
        if baseline_zip:
            ensure_names |= set(baseline_matched_names)
        target_nodes = [node_by_name[n] for n in sorted(ensure_names)]
        if not ensure_nodes_running(client, project_id, target_nodes,
                                    allow_start=args.start, timeout=args.start_timeout):
            result["status"] = "NODE_NOT_STARTED"
            had_node_failure = True
            if not args.keep_going:
                stop_reason = "node_not_started"
                break
            continue

        if not pre_wait_done and args.pre_import_wait > 0:
            info(f"等待 {args.pre_import_wait} 秒让设备服务就绪后再导入配置 ...")
            time.sleep(args.pre_import_wait)
            pre_wait_done = True

        # 可选：先导入基线配置重置设备
        if baseline_zip:
            info("导入基线配置重置设备 ...")
            reset_ok, _ = import_configs(
                client, project_id, baseline_zip,
                username=args.username, password=args.password,
                retries=args.retries, timeout=args.timeout, interval=args.interval,
                label="基线配置",
            )
            if not reset_ok:
                err(f"场景 {scenario_name}: 基线配置导入失败")
                result["status"] = "BASELINE_FAIL"
                if not args.keep_going:
                    stop_reason = "baseline_fail"
                    break
                continue
            ok("基线配置重置完成")

        imported, data = import_configs(
            client, project_id, scenario_zip,
            username=args.username, password=args.password,
            retries=args.retries, timeout=args.timeout, interval=args.interval,
            label=f"场景 {scenario_name}",
        )
        if not imported:
            err(f"场景 {scenario_name}: 配置导入失败")
            result["status"] = "IMPORT_FAIL"
            if not args.keep_going:
                stop_reason = "import_fail"
                break
            continue

        ok(f"场景 {scenario_name}: 配置导入完成（{len(matched_names)} 个设备）")
        print_import_summary(data)
        result["status"] = "OK"

        if args.settle_wait > 0:
            info(f"等待 {args.settle_wait} 秒让协议/业务收敛 ...")
            time.sleep(args.settle_wait)

    # 5) 汇总
    print()
    processed = {r["name"] for r in results}
    unprocessed = [name for name, _ in scenarios if name not in processed]
    skipped = len(unprocessed)
    failed = [r for r in results if r["status"] not in ("OK", "READY")]

    if args.dry_run:
        ready = sum(1 for r in results if r["status"] == "READY")
        info(f"dry-run 汇总: 可执行 {ready}/{len(scenarios)} 个场景"
             + (f"，未检查 {skipped} 个" if skipped else ""))
        for r in results:
            extra_info = []
            if r["extra"]:
                extra_info.append(f"多余配置 {len(r['extra'])} 个")
            if r["missing"]:
                extra_info.append(f"缺配置节点 {len(r['missing'])} 个")
            suffix = "（" + "，".join(extra_info) + "）" if extra_info else ""
            line = f"  {r['name']}: {r['status']}（匹配 {r['matched']} 个设备）{suffix}"
            if r["status"] == "READY":
                info(line)
            else:
                err(line)
        for name in unprocessed:
            warn(f"  {name}: 未检查（因前面的失败而中止）")
        return 0 if not failed and not unprocessed else 1

    ok_count = sum(1 for r in results if r["status"] == "OK")
    info(f"批量配置还原汇总: 成功 {ok_count}/{len(scenarios)} 个场景"
         + (f"，未执行 {skipped} 个" if skipped else ""))
    for r in results:
        if r["status"] == "OK":
            ok(f"  {r['name']}: OK（{r['matched']} 个设备）")
        else:
            err(f"  {r['name']}: {r['status']}（匹配 {r['matched']} 个设备）")
    for name in unprocessed:
        warn(f"  {name}: 未执行（因前面的失败而中止）")
    if stop_reason:
        info(f"中止原因: {stop_reason}")

    if ok_count == len(scenarios):
        return 0
    if had_node_failure and all(r["status"] in ("OK", "NODE_NOT_STARTED") for r in results):
        return 3
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        err("用户中断")
        sys.exit(130)
