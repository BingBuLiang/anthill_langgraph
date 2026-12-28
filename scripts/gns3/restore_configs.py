#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把设备配置还原到 GNS3 项目中的对应节点。

依赖同目录下的 restore_topology.py（复用其中的 GNS3Client / 日志工具），
零第三方依赖，直接使用标准库 urllib（不读取系统代理）。

工作流程:
    1. 收集配置（目录、扁平/带子目录的 zip、单个 .cfg；目录/文件没有 .cfg 时
       由 echo_to_configs 按回显数据 display current-configuration 解析），
       按文件名(去 .cfg)或回显设备名作为设备名
    2. 通过 v3 API 获取目标项目的节点列表，与配置按“节点名 == cfg 文件名”匹配
    3. 检查目标节点运行状态；未启动时可加 --start 自动启动并等待全部 started
    4. 把匹配上的配置重新打包成“根目录扁平 ZIP”（去除子目录前缀）
    5. 上传到配置导入接口并轮询进度:
         POST {app}/application/projects/{project_id}/config/import
             multipart/form-data, 字段名 import_config, 值为 ZIP
         GET  {app}/application/projects/{project_id}/config/import/progress
             progress >= 100 成功, progress == -1 失败（可重试）

用法:
    python restore_configs.py --configs net_22nodes/config_files \\
        --project-name "restored_CampusNetwork(Hub-spoke)-for-GSMA" --start

    python restore_configs.py --configs "CampusNetwork(Hub-spoke)-for-GSMA_configs.zip" \\
        --project-name restored_CampusNetwork_Hub-spoke-for-GSMA

    # 先干跑看看匹配情况（只读，不上传）
    python restore_configs.py --configs net_22nodes/config_files --project-name <名称> --dry-run

    # 直接使用设备回显目录（自动解析为 cfg）
    python restore_configs.py --configs net_22nodes/replay --project-name <名称> --start
"""

import argparse
import base64
import io
import os
import sys
import time
import uuid
import zipfile
import urllib.error
import urllib.request
from collections import Counter

from restore_topology import (
    GNS3Client,
    Resp,
    RestoreError,
    TransportError,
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
from echo_to_configs import EchoError, collect_echo_configs, format_issue

NO_PROXY = {"http": None, "https": None}


# ---------------------------------------------------------------------------
# 收集配置
# ---------------------------------------------------------------------------

def _add_cfg(entries: dict, stem: str, data: bytes, source: str) -> None:
    if stem in entries:
        raise RestoreError(f"配置重名: '{stem}' 同时存在于多个来源（后者: {source}），无法确定用哪一份")
    entries[stem] = data


def _collect_echo_configs(config_path: str, allow_truncated_echo: bool = False) -> dict:
    """目录/文件中没有 .cfg 时，尝试按回显数据（display current-configuration）解析。"""
    try:
        entries, issues = collect_echo_configs(config_path, allow_incomplete=allow_truncated_echo)
    except EchoError as exc:
        raise RestoreError(
            f"未在 {config_path} 中找到任何 .cfg 或可用回显数据: {exc}"
        )
    for issue in issues:
        if issue.get("skipped"):
            warn("已跳过回显 " + format_issue(issue))
        else:
            warn("回显提示 " + format_issue(issue))
    if not entries:
        raise RestoreError(
            f"未在 {config_path} 中找到任何可用的配置（.cfg 或回显数据）；"
            f"请检查回显内容或设备名是否可识别"
        )
    skipped = sum(1 for i in issues if i.get("skipped"))
    extra = f"，跳过 {skipped} 个" if skipped else ""
    info(f"已从回显数据解析 {len(entries)} 个设备配置{extra}: {config_path}")
    return entries


def collect_configs(config_path: str, allow_truncated_echo: bool = False) -> dict:
    """返回 {设备名: cfg 原始字节}。

    支持目录（递归）、zip、单个 cfg 文件，以及回显数据来源：
      - replay 结构目录（<设备名>/display_current-configuration.txt）
      - 扁平回显目录（<设备名>.txt）或单个回显文本文件
      - JSON 回显（device_name + commands["display current-configuration"]）
    目录/文件中存在 .cfg 时优先使用 .cfg；没有 .cfg 时才解析回显数据。
    """
    if not os.path.exists(config_path):
        raise RestoreError(f"配置路径不存在: {config_path}")

    entries = {}

    if os.path.isdir(config_path):
        for root, dirs, files in os.walk(config_path):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
            for fn in sorted(files):
                if not fn.lower().endswith(".cfg"):
                    continue
                stem = fn[:-4]
                full = os.path.join(root, fn)
                try:
                    with open(full, "rb") as f:
                        data = f.read()
                except OSError as exc:
                    raise RestoreError(f"读取配置失败: {full}: {exc}")
                _add_cfg(entries, stem, data, full)
        if not entries:
            return _collect_echo_configs(config_path, allow_truncated_echo)
        source_desc = f"目录 {config_path}"
    elif config_path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(config_path) as zf:
                for name in sorted(zf.namelist()):
                    if name.endswith("/") or name.endswith("\\"):
                        continue
                    norm = name.replace("\\", "/")
                    parts = [p for p in norm.split("/") if p]
                    if not parts or "__MACOSX" in parts:
                        continue
                    base = parts[-1]
                    if base.startswith("._") or not base.lower().endswith(".cfg"):
                        continue
                    stem = base[:-4]
                    try:
                        data = zf.read(name)
                    except (KeyError, zipfile.BadZipFile) as exc:
                        raise RestoreError(f"读取压缩包内的配置失败: {name}: {exc}")
                    _add_cfg(entries, stem, data, f"{config_path}!{name}")
        except zipfile.BadZipFile as exc:
            raise RestoreError(f"不是合法的 ZIP 文件: {config_path}: {exc}")
        if not entries:
            raise RestoreError(f"未在压缩包 {config_path} 中找到任何 .cfg（回显数据请先解压成目录）")
        source_desc = f"压缩包 {config_path}"
    elif config_path.lower().endswith(".cfg") and os.path.isfile(config_path):
        stem = os.path.basename(config_path)[:-4]
        with open(config_path, "rb") as f:
            _add_cfg(entries, stem, f.read(), config_path)
        source_desc = f"单文件 {config_path}"
    elif os.path.isfile(config_path):
        return _collect_echo_configs(config_path, allow_truncated_echo)
    else:
        raise RestoreError(f"不支持的配置路径（需要目录 / zip / .cfg / 回显文件）: {config_path}")

    if not entries:
        raise RestoreError(f"未在 {config_path} 中找到任何 .cfg 配置文件")

    empty = sorted(stem for stem, data in entries.items() if not data.strip())
    if empty:
        warn(f"以下配置内容为空，仍会包含在 ZIP 中: {', '.join(empty)}")

    info(f"已从{source_desc} 收集到 {len(entries)} 个 .cfg 配置")
    return entries


# ---------------------------------------------------------------------------
# 项目解析与节点匹配
# ---------------------------------------------------------------------------

def resolve_project(client: GNS3Client, project_id: str, project_name: str):
    if project_id:
        project_id = project_id.strip()
        resp = client.request_v3("GET", f"/v3/projects/{project_id}", timeout=20)
        if resp.status == 404:
            raise RestoreError(f"项目不存在: {project_id}")
        if not (200 <= resp.status < 300):
            # 某些后端不支持单个项目查询，退回到项目列表匹配
            warn(f"查询项目详情返回 HTTP {resp.status}，改用项目列表确认")
            return project_id, ""
        data = resp.json_or_empty()
        name = data.get("name", "") if isinstance(data, dict) else ""
        return project_id, name

    if not project_name:
        raise RestoreError("必须指定 --project-id 或 --project-name")

    pid = client.find_project_by_name(project_name)
    if not pid:
        projects = []
        try:
            projects = client.list_projects()
        except RestoreError:
            pass
        names = [p.get("name", "") for p in projects if isinstance(p, dict) and p.get("name")]
        hint = ""
        if names:
            sample = ", ".join(names[:10])
            hint = f"；现有项目示例: {sample}" + (" ..." if len(names) > 10 else "")
        raise RestoreError(f"未找到名为 '{project_name}' 的项目{hint}")
    return pid, project_name


def match_configs_to_nodes(configs: dict, nodes: list):
    node_by_name = {}
    for node in nodes:
        if isinstance(node, dict) and node.get("name") and node.get("node_id"):
            node_by_name[node["name"]] = node
    matched_names = sorted(name for name in configs if name in node_by_name)
    extra_names = sorted(name for name in configs if name not in node_by_name)
    missing_names = sorted(name for name in node_by_name if name not in configs)
    return node_by_name, matched_names, extra_names, missing_names


# ---------------------------------------------------------------------------
# 构建扁平 ZIP
# ---------------------------------------------------------------------------

def build_flat_zip(entries: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for stem in sorted(entries):
            zf.writestr(f"{stem}.cfg", entries[stem])
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 配置文件上传 / 进度接口（旧平台 /application 自定义后端；默认与 v3 同端口 3080）
# ---------------------------------------------------------------------------

def _config_api_bases(client: GNS3Client):
    bases = [client.app_base]
    if client.api_base not in bases:
        bases.append(client.api_base)
    return bases


def _auth_headers(client: GNS3Client, username: str, password: str):
    headers = []
    if username and password:
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        headers.append(f"Basic {token}")
    if client.token:
        headers.append(f"Bearer {client.token}")
    headers.append(None)
    return headers


def _send_raw(client: GNS3Client, method: str, url: str, data: bytes, headers: dict, timeout: int) -> Resp:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with client.opener.open(req, timeout=timeout) as resp:
            return Resp(resp.status, resp.read())
    except urllib.error.HTTPError as exc:
        return Resp(exc.code, exc.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransportError(f"{method} {url} 请求失败: {exc}")


def request_config_api(client: GNS3Client, method: str, path: str,
                       data: bytes = None, content_type: str = None,
                       username: str = "", password: str = "",
                       timeout: int = 60) -> Resp:
    """访问 /application 配置接口：优先 app 端口，认证方式逐个尝试 Basic/Bearer/无。"""
    last_error = ""
    last_resp = None
    auth_variants = _auth_headers(client, username, password)

    for base in _config_api_bases(client):
        url = f"{base}{path}"
        for auth in auth_variants:
            headers = {"accept": "application/json"}
            if content_type:
                headers["Content-Type"] = content_type
            if auth:
                headers["Authorization"] = auth
            try:
                resp = _send_raw(client, method, url, data, headers, timeout)
            except TransportError as exc:
                last_error = str(exc)
                break  # 换下一个 base
            last_resp = resp
            if resp.status in (401, 403):
                last_error = f"{method} {url} 认证失败 HTTP {resp.status}"
                continue  # 换下一种认证方式
            if resp.status in (404, 405):
                last_error = f"{method} {url} 返回 HTTP {resp.status}"
                break  # 换下一个 base
            return resp

    detail = last_resp.text[:300] if last_resp is not None else ""
    hint = ""
    if "认证失败" in last_error or "HTTP 401" in last_error or "HTTP 403" in last_error:
        hint = "；请检查 --username/--password（或环境变量 GNS3_USERNAME/GNS3_PASSWORD）是否正确"
    raise RestoreError(f"配置接口请求失败 {method} {path}: {last_error} {detail}{hint}".strip())


def build_multipart_zip(field_name: str, filename: str, zip_bytes: bytes):
    boundary = "----GNS3ConfigBoundary" + uuid.uuid4().hex
    crlf = b"\r\n"
    chunks = [
        f"--{boundary}".encode() + crlf,
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"'.encode() + crlf,
        b"Content-Type: application/zip" + crlf,
        crlf,
        zip_bytes,
        crlf,
        f"--{boundary}--".encode() + crlf,
    ]
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def upload_config_zip(client: GNS3Client, project_id: str, zip_bytes: bytes,
                      filename: str = "configs.zip", username: str = "", password: str = ""):
    path = f"/application/projects/{project_id}/config/import"
    body, content_type = build_multipart_zip("import_config", filename, zip_bytes)
    resp = request_config_api(
        client, "POST", path, data=body, content_type=content_type,
        username=username, password=password, timeout=180,
    )
    if resp.status == 204 or 200 <= resp.status < 300:
        return True, resp.text
    return False, f"HTTP {resp.status} {resp.text[:500]}"


def extract_import_errors(data) -> list:
    """从进度响应中提取失败设备列表 [(cfg_file_name, error_msg), ...]。"""
    errors = []
    if not isinstance(data, dict):
        return errors
    infos = data.get("import_infos")
    if not isinstance(infos, dict):
        return errors
    for key, item in infos.items():
        if not isinstance(item, dict):
            continue
        if str(item.get("status", "")).lower() == "error":
            errors.append((
                item.get("cfg_file_name") or str(key),
                item.get("error_msg") or "",
            ))
    return errors


def wait_import_progress(client: GNS3Client, project_id: str,
                         username: str = "", password: str = "",
                         timeout: int = 600, interval: int = 2):
    """轮询导入进度。返回 (status, data): status ∈ ok / retry / fail。"""
    path = f"/application/projects/{project_id}/config/import/progress"
    start = time.time()
    last_progress = None

    while True:
        try:
            resp = request_config_api(
                client, "GET", path, username=username, password=password, timeout=15,
            )
        except RestoreError as exc:
            warn(f"查询导入进度失败: {exc}")
            return "fail", None
        if not (200 <= resp.status < 300):
            warn(f"查询导入进度返回 HTTP {resp.status}: {resp.text[:200]}")
            return "fail", None
        try:
            data = resp.json()
        except RestoreError as exc:
            warn(f"导入进度响应解析失败: {exc}")
            return "fail", None
        if not isinstance(data, dict):
            return "fail", None

        progress = data.get("progress", 0)
        if isinstance(progress, bool) or not isinstance(progress, (int, float)):
            progress = 0

        if progress >= 100:
            return "ok", data
        if progress == -1:
            errors = extract_import_errors(data)
            if errors:
                print("  以下设备导入失败:")
                for cfg_name, msg in errors:
                    print(f"    - {cfg_name}: {msg}")
            return "retry", data

        if progress != last_progress:
            print(f"  导入进度: {int(progress)}%")
            last_progress = progress

        if time.time() - start >= timeout:
            warn(f"导入超时（超过 {timeout}s 未完成）")
            return "fail", data
        time.sleep(interval)


def print_import_summary(data) -> None:
    if not isinstance(data, dict):
        return
    infos = data.get("import_infos")
    if not isinstance(infos, dict) or not infos:
        return
    status_counter = Counter()
    errors = []
    for key, item in infos.items():
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "unknown")).lower()
        status_counter[status] += 1
        if status == "error":
            errors.append((item.get("cfg_file_name") or str(key), item.get("error_msg") or ""))
    summary = ", ".join(f"{k} {v}" for k, v in sorted(status_counter.items()))
    info(f"导入明细: {summary}")
    if errors:
        err("以下设备导入失败:")
        for cfg_name, msg in errors:
            err(f"  - {cfg_name}: {msg}")


# ---------------------------------------------------------------------------
# 启动节点
# ---------------------------------------------------------------------------

def ensure_nodes_running(client: GNS3Client, project_id: str, target_nodes: list,
                         allow_start: bool, timeout: int, poll_interval: int = 5) -> bool:
    target_ids = {n["node_id"] for n in target_nodes}
    stopped = [n for n in target_nodes if n.get("status") != "started"]
    if not stopped:
        ok(f"目标 {len(target_nodes)} 个节点均已处于 started 状态")
        return True

    names = ", ".join(str(n.get("name") or n.get("node_id")) for n in stopped)
    if not allow_start:
        warn(f"以下 {len(stopped)} 个目标节点尚未启动: {names}")
        err("请先在 GNS3 中启动这些节点，或加 --start 由脚本自动启动并等待就绪。")
        return False

    info(f"以下 {len(stopped)} 个目标节点尚未启动，开始启动: {names}")
    request_failures = []
    for node in stopped:
        node_id = node["node_id"]
        name = node.get("name") or node_id
        status = node.get("status")
        if status == "starting":
            info(f"  已在启动中: {name}")
            continue
        try:
            resp = client.start_node(project_id, node_id)
        except RestoreError as exc:
            request_failures.append((name, str(exc)))
            continue
        if 200 <= resp.status < 300 or resp.status == 409:
            info(f"  已下发启动: {name}")
        else:
            request_failures.append((name, f"HTTP {resp.status} {resp.text[:200]}"))

    if request_failures:
        err("以下节点启动请求失败:")
        for name, reason in request_failures:
            err(f"  - {name}: {reason}")

    deadline = time.time() + timeout
    last_progress = None
    while True:
        try:
            current = client.get_nodes(project_id)
        except RestoreError as exc:
            warn(f"查询节点状态失败: {exc}")
            return False
        status_by_id = {
            n.get("node_id"): n.get("status", "unknown")
            for n in current if isinstance(n, dict)
        }
        started = sum(1 for nid in target_ids if status_by_id.get(nid) == "started")
        progress = (started, len(target_ids))
        if progress != last_progress:
            info(f"  目标节点启动进度: {started}/{len(target_ids)} started")
            last_progress = progress
        if started == len(target_ids):
            ok("目标节点已全部启动 (started)")
            return True
        if time.time() >= deadline:
            pending = []
            for node in target_nodes:
                nid = node["node_id"]
                if status_by_id.get(nid) != "started":
                    pending.append(f"{node.get('name')}({status_by_id.get(nid, 'unknown')})")
            err(f"等待节点启动超时（{timeout}s），未启动: {', '.join(pending)}")
            return False
        time.sleep(poll_interval)


def import_configs(client: GNS3Client, project_id: str, zip_bytes: bytes,
                   username: str = "", password: str = "",
                   retries: int = 3, timeout: int = 600, interval: int = 2,
                   label: str = "配置"):
    """上传配置 ZIP 并轮询导入进度（含 progress=-1 / 上传失败重试）。

    返回 (imported: bool, data: dict | None)。
    """
    attempts = max(1, retries)
    success_data = None
    for attempt in range(1, attempts + 1):
        info(f"上传{label} ZIP（第 {attempt}/{attempts} 次）...")
        try:
            uploaded, upload_msg = upload_config_zip(
                client, project_id, zip_bytes, filename="configs.zip",
                username=username, password=password,
            )
        except RestoreError as exc:
            warn(f"上传失败: {exc}")
            uploaded, upload_msg = False, str(exc)

        if not uploaded:
            warn(f"上传{label} ZIP 失败: {upload_msg}")
            if attempt < attempts:
                time.sleep(2)
                continue
            break

        info("上传成功，开始轮询导入进度 ...")
        status, data = wait_import_progress(
            client, project_id, username=username, password=password,
            timeout=timeout, interval=interval,
        )
        if status == "ok":
            success_data = data
            break
        if status == "retry":
            warn("本次导入返回失败(progress=-1)")
            if attempt < attempts:
                info("2 秒后重试 ...")
                time.sleep(2)
                continue
            break
        # fail / 超时
        break
    return success_data is not None, success_data


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="把设备配置还原到 GNS3 项目的对应节点（按 节点名 == cfg 文件名 匹配）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--configs", required=True,
                        help="配置来源：目录（递归找 .cfg，若没有 .cfg 则按回显数据解析）、zip 或单个 .cfg/回显文件")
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
    parser.add_argument("--start", action="store_true",
                        help="目标节点未启动时自动启动并等待全部 started")
    parser.add_argument("--start-timeout", type=int, default=600,
                        help="等待节点启动完成的超时时间（秒）")
    parser.add_argument("--pre-import-wait", type=int, default=10,
                        help="节点全部 started 后、导入配置前的等待秒数（让设备服务就绪）")
    parser.add_argument("--timeout", type=int, default=600,
                        help="单次配置导入的进度轮询超时时间（秒）")
    parser.add_argument("--interval", type=int, default=2, help="进度轮询间隔（秒）")
    parser.add_argument("--retries", type=int, default=3,
                        help="导入失败(progress=-1)或上传失败时的最大尝试次数")
    parser.add_argument("--strict", action="store_true",
                        help="存在项目中没有对应节点的多余 cfg 时直接报错（默认跳过并告警）")
    parser.add_argument("--require-all", action="store_true",
                        help="项目中有节点没有对应 cfg 时直接报错（默认告警并继续）")
    parser.add_argument("--save-zip", default=None,
                        help="可选：把最终用于上传的扁平 ZIP 另存到该路径")
    parser.add_argument("--allow-truncated-echo", action="store_true",
                        help="回显数据没有 return 结尾（可能被截断）时仍保留（默认跳过）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只读取项目节点并展示匹配结果，不启动节点、不上传配置")
    args = parser.parse_args()

    try:
        configs = collect_configs(args.configs, allow_truncated_echo=args.allow_truncated_echo)
    except RestoreError as exc:
        err(str(exc))
        return 1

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
    except RestoreError as exc:
        err(str(exc))
        return 1
    ok(f"目标项目: {resolved_name or '(未知名称)'} (project_id={project_id})")

    try:
        nodes = client.get_nodes(project_id)
    except RestoreError as exc:
        err(f"获取项目节点失败: {exc}")
        return 1
    if not nodes:
        err("目标项目中没有节点，请先还原拓扑")
        return 1

    node_by_name, matched_names, extra_names, missing_names = match_configs_to_nodes(configs, nodes)
    info(f"项目节点 {len(node_by_name)} 个，配置 {len(configs)} 个，成功匹配 {len(matched_names)} 个")

    if extra_names:
        msg = f"以下 {len(extra_names)} 个配置在项目中没有同名节点，将被跳过: {', '.join(extra_names[:20])}"
        if len(extra_names) > 20:
            msg += f" ... 等共 {len(extra_names)} 个"
        if args.strict:
            err(msg + "（--strict 模式下终止）")
            return 1
        warn(msg)
    if missing_names:
        msg = f"以下 {len(missing_names)} 个节点没有对应配置，将保持原配置不变: {', '.join(missing_names[:20])}"
        if len(missing_names) > 20:
            msg += f" ... 等共 {len(missing_names)} 个"
        if args.require_all:
            err(msg + "（--require-all 模式下终止）")
            return 1
        warn(msg)

    if not matched_names:
        err("没有任何配置能与项目节点匹配，请确认配置文件命名与目标项目是否对应")
        return 1

    matched_entries = {name: configs[name] for name in matched_names}
    zip_bytes = build_flat_zip(matched_entries)
    info(f"已生成扁平 ZIP: {len(matched_entries)} 个 .cfg，{len(zip_bytes)} 字节")
    if args.save_zip:
        try:
            with open(args.save_zip, "wb") as f:
                f.write(zip_bytes)
            ok(f"已保存待上传 ZIP: {args.save_zip}")
        except OSError as exc:
            err(f"保存 ZIP 失败: {exc}")
            return 1

    target_nodes = [node_by_name[name] for name in matched_names]
    if args.dry_run:
        info("dry-run 模式：不启动节点、不上传配置")
        status_counter = Counter(n.get("status", "unknown") for n in target_nodes)
        info("目标节点当前状态: " + ", ".join(f"{k} {v}" for k, v in sorted(status_counter.items())))
        info("待导入设备: " + ", ".join(matched_names[:20]) + (" ..." if len(matched_names) > 20 else ""))
        return 0

    if not ensure_nodes_running(client, project_id, target_nodes,
                                allow_start=args.start, timeout=args.start_timeout):
        return 3

    if args.pre_import_wait > 0:
        info(f"等待 {args.pre_import_wait} 秒让设备服务就绪后再导入配置 ...")
        time.sleep(args.pre_import_wait)

    imported, success_data = import_configs(
        client, project_id, zip_bytes,
        username=args.username, password=args.password,
        retries=args.retries, timeout=args.timeout, interval=args.interval,
        label="配置",
    )
    if not imported:
        err("配置还原失败，请根据上方错误信息检查 cfg 内容或设备状态")
        return 2

    ok(f"配置导入完成: 项目 {resolved_name or project_id}，共提交 {len(matched_entries)} 个设备配置")
    print_import_summary(success_data)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        err("用户中断")
        sys.exit(130)
