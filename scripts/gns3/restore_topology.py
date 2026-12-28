#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从导出的拓扑 JSON 还原 topology 到 GNS3。

JSON 结构来源: gns3_tools.generate_topo_data() 导出的
    {"nodes": [...], "links": [...]}（例如 topo_data_replaced1.json）

流程:
    1. 读取并校验 JSON（节点/链路引用关系、端口字段）
    2. 重新分配 uuid（node_id / link_id），保证在新项目里全局唯一
    3. 在 GNS3 创建项目（默认 POST /emulation/projects；无该后端时自动改用标准 v3 API POST /v3/projects）
    4. 部署拓扑（默认 POST /application/projects/{project_id}/topo；
       自动回退时走标准 v3 API：逐个 POST /v3/projects/{id}/nodes、POST /v3/projects/{id}/links）
       * v3 模式下 GNS3 3.x 的 NodeCreate 只认通用顶层字段 + properties：
         docker 的 image/adapters、qemu 的 hda_disk_image/adapters/ram 等必须放进 properties，
         否则会被 controller 静默丢弃、compute 报 422 "Field required: image"
         （emulation 后端仍按原格式在顶层提交 image/adapter_numbers）
    5. 通过 v3 API 校验节点数、链路数、名称与端口对应关系
    6. 可选: 启动全部节点（--start），并等待全部进入 started 状态

两种部署后端:
    * emulation: 平台自定义后端（/emulation/*、/application/*），旧服务器 3080+8000 使用
    * v3: 标准 GNS3 REST API（/v3/projects、/nodes、/links），只有 3080 端口的纯 v3 服务器（默认）
    --api-mode auto（默认）会先用只读请求探测，再自动选择；--probe 可单独诊断服务器。
    默认只访问 --api-port（3080），不会访问 8000；只有旧平台自定义后端才需要显式加 --app-port 8000。

兼容两种 JSON 导出格式:
    A. 精简格式（如 1-topo_data_64.json）: 节点只有 image / adapter_numbers，没有 properties。
       qemu 节点会补默认 platform=x86_64、hda_disk_interface=ide；可用 --qemu-profile 指定一份
       完整导出（如 2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json），按镜像名补全 ram/cpus/adapter_type 等。
    B. GNS3 原始项目导出（如 2-CampusNetwork...json）: 节点带完整 properties 与 ports 表。

零第三方依赖，直接使用标准库 urllib（不读取系统代理，访问内网 GNS3）。

用法:
    python restore_topology.py 1-topo_data_64.json --host 10.139.194.174 --project-name my_project
    python restore_topology.py 1-topo_data_64.json --qemu-profile 2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json
    python restore_topology.py topo_data_replaced1.json --project-name my_restore --start
    python restore_topology.py topo_data_replaced1.json --host 10.139.194.174 --probe
    python restore_topology.py topo_data_replaced1.json --dry-run
"""

import argparse
import base64
import json
import os
import socket
import sys
import time
import uuid
import urllib.error
import urllib.request
from collections import Counter

DEFAULT_HOST = os.environ.get("GNS3_HOST", "10.139.194.174")
DEFAULT_API_PORT = 3080
DEFAULT_APP_PORT = None  # 默认只访问 3080；旧平台自定义后端需要时显式传 --app-port 8000
DEFAULT_USERNAME = os.environ.get("GNS3_USERNAME", "admin")
DEFAULT_PASSWORD = os.environ.get("GNS3_PASSWORD", "admin")


class RestoreError(RuntimeError):
    """还原流程中的可预期错误。"""


class TransportError(RestoreError):
    """网络层错误（连接失败、超时等）。"""


class BackendUnavailableError(RestoreError):
    """自定义后端（/emulation/*、/application/*）不可用：端口不可达、路由不存在或认证被拒。"""


class Resp:
    def __init__(self, status: int, raw: bytes):
        self.status = status
        self.raw = raw or b""

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8", errors="replace")

    def json(self):
        if not self.raw:
            return None
        try:
            return json.loads(self.raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RestoreError(f"响应不是合法 JSON: {exc}; 内容: {self.text[:300]}")

    def json_or_empty(self):
        if not self.raw.strip():
            return {}
        try:
            return json.loads(self.raw.decode("utf-8"))
        except ValueError:
            return {}


def info(msg):
    print(f"[信息] {msg}")


def ok(msg):
    print(f"[成功] {msg}")


def warn(msg):
    print(f"[警告] {msg}")


def err(msg):
    print(f"[错误] {msg}", file=sys.stderr)


def _transport_reason(exc) -> str:
    """从 TransportError('POST http://... 请求失败: <原因>') 里提取真正的原因。"""
    text = str(exc)
    marker = "请求失败: "
    if marker in text:
        text = text.split(marker, 1)[1]
    return f"连接失败（{text}）"


def _is_refused(exc) -> bool:
    text = str(exc).lower()
    return "10061" in text or "connection refused" in text or "积极拒绝" in text


# ---------------------------------------------------------------------------
# JSON 读取与校验
# ---------------------------------------------------------------------------

def _as_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def load_and_validate(json_path: str, qemu_profile: dict = None) -> dict:
    try:
        with open(json_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RestoreError(f"找不到拓扑文件: {json_path}")
    except ValueError as exc:
        raise RestoreError(f"拓扑文件不是合法 JSON: {exc}")

    if not isinstance(data, dict):
        raise RestoreError("JSON 顶层必须是对象，且包含 nodes 与 links")

    raw_nodes = data.get("nodes")
    raw_links = data.get("links")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise RestoreError("JSON 缺少非空的 nodes 列表")
    if not isinstance(raw_links, list):
        raise RestoreError("JSON 缺少 links 列表")

    errors = []
    nodes = []
    seen_ids = set()
    seen_names = set()
    port_maps = {}
    profile_hits = set()

    for idx, node in enumerate(raw_nodes):
        tag = f"nodes[{idx}]"
        if not isinstance(node, dict):
            errors.append(f"{tag} 不是对象")
            continue
        node_id = node.get("node_id")
        name = node.get("name")
        if not isinstance(node_id, str) or not node_id.strip():
            errors.append(f"{tag} 缺少有效的 node_id")
            continue
        if node_id in seen_ids:
            errors.append(f"{tag} node_id 重复: {node_id}")
            continue
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{tag} 缺少有效的 name")
            continue
        if name in seen_names:
            errors.append(f"{tag} name 重复: {name}（配置还原按 name 匹配，必须唯一）")
            continue
        seen_ids.add(node_id)
        seen_names.add(name)

        node_type = node.get("node_type")
        # 兼容两种导出来源：
        #   A. generate_topo_data() 生成的精简格式: image / adapter_numbers 在顶层
        #   B. GNS3 原始项目导出: image 在 properties.image（QEMU 为 properties.hda_disk_image）
        props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        image = node.get("image") or props.get("image") or props.get("hda_disk_image") or ""
        if not isinstance(node_type, str) or not node_type.strip():
            errors.append(f"{tag}({name}) 缺少 node_type")
        if not isinstance(image, str) or not image.strip():
            errors.append(f"{tag}({name}) 缺少 image")
        elif isinstance(node_type, str) and node_type == "qemu" and isinstance(qemu_profile, dict):
            # 精简格式 JSON 的 qemu 节点没有 properties（ram/cpus/adapter_type/platform 等），
            # 按磁盘镜像名从完整导出（--qemu-profile）补全缺失字段。
            template = qemu_profile.get(image)
            if isinstance(template, dict):
                props = dict(props)
                for key, value in template.items():
                    if key == "adapters":
                        continue  # 适配器数量以本 JSON 的 adapter_numbers / 链路为准
                    if props.get(key) in (None, "", [], {}):
                        props[key] = value
                profile_hits.add(image)

        adapter_numbers = node.get("adapter_numbers")
        if not _as_int(adapter_numbers) or adapter_numbers < 0:
            prop_adapters = props.get("adapters")
            if _as_int(prop_adapters) and prop_adapters >= 0:
                adapter_numbers = prop_adapters
        if not _as_int(adapter_numbers) or adapter_numbers < 0:
            raw_ports = node.get("ports")
            if isinstance(raw_ports, list) and raw_ports:
                adapter_numbers = len(raw_ports)
            else:
                adapter_numbers = None  # 稍后按链路里最大 adapter_number 推算

        # 原始导出节点带 ports 列表，可据此把 (adapter_number, port_number) 还原成端口名
        ports_map = {}
        raw_ports = node.get("ports")
        if isinstance(raw_ports, list):
            for port_info in raw_ports:
                if not isinstance(port_info, dict):
                    continue
                pa = port_info.get("adapter_number")
                pp = port_info.get("port_number")
                pname = port_info.get("name") or port_info.get("short_name") or ""
                if _as_int(pa) and _as_int(pp) and isinstance(pname, str) and pname:
                    ports_map.setdefault((pa, pp), pname)
        port_maps[node_id] = ports_map

        x = node.get("x", 100)
        y = node.get("y", 100)
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            errors.append(f"{tag}({name}) 的 x/y 不是数字")
            continue

        console_type = node.get("console_type")
        if not isinstance(console_type, str) or not console_type.strip():
            console_type = props.get("console_type") if isinstance(props.get("console_type"), str) else ""
        console_type = console_type.strip() if isinstance(console_type, str) else ""
        if not console_type and node_type in ("docker", "qemu"):
            console_type = "telnet"  # 这些网络设备镜像默认通过 telnet 控制台操作

        symbol = node.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            symbol = ""

        v3_properties = _build_v3_properties(
            node_type if isinstance(node_type, str) else "",
            image if isinstance(image, str) else "",
            adapter_numbers,
            props,
        )

        nodes.append({
            "node_id": node_id,
            "name": name,
            "node_type": node_type if isinstance(node_type, str) else "",
            "image": image if isinstance(image, str) else "",
            "adapter_numbers": adapter_numbers,
            "x": x,
            "y": y,
            # 以下字段供标准 v3 API 部署使用（emulation 后端 payload 不提交）
            "console_type": console_type,
            "symbol": symbol,
            "custom_adapters": _clean_custom_adapters(node.get("custom_adapters")),
            "v3_properties": v3_properties,
        })

    node_by_id = {n["node_id"]: n for n in nodes}
    max_adapter = {n["node_id"]: 0 for n in nodes}
    links = []
    link_signatures = Counter()
    unresolved_ports = []

    for idx, link in enumerate(raw_links):
        tag = f"links[{idx}]"
        if not isinstance(link, dict):
            errors.append(f"{tag} 不是对象")
            continue
        endpoints = link.get("nodes")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            errors.append(f"{tag} 的 nodes 必须是长度为 2 的列表")
            continue

        normalized_endpoints = []
        bad = False
        for j, ep in enumerate(endpoints):
            etag = f"{tag}.nodes[{j}]"
            if not isinstance(ep, dict):
                errors.append(f"{etag} 不是对象")
                bad = True
                continue
            nid = ep.get("node_id")
            if nid not in node_by_id:
                errors.append(f"{etag} 引用了不存在的 node_id: {nid}")
                bad = True
                continue
            adapter = ep.get("adapter_number", 0)
            port = ep.get("port_number", 0)
            if not _as_int(adapter) or adapter < 0:
                errors.append(f"{etag} 的 adapter_number 无效: {adapter!r}")
                bad = True
                continue
            if not _as_int(port) or port < 0:
                errors.append(f"{etag} 的 port_number 无效: {port!r}")
                bad = True
                continue
            port_name = ep.get("port_name")
            if not isinstance(port_name, str):
                port_name = ""
            port_name = port_name.strip()
            node_name = node_by_id[nid]["name"]
            if not port_name:
                # 原始 GNS3 导出链路里没有 port_name，用节点 ports 表按编号还原
                port_name = port_maps.get(nid, {}).get((adapter, port), "")
                if not port_name:
                    unresolved_ports.append(f"{node_name} adapter={adapter} port={port}")
            if ep.get("name") and ep.get("name") != node_name:
                warn(f"{etag} 的 name({ep.get('name')}) 与节点表({node_name})不一致，以节点表为准")
            max_adapter[nid] = max(max_adapter[nid], adapter)
            normalized_endpoints.append({
                "node_id": nid,
                "name": node_name,
                "port_name": port_name,
                "adapter_number": adapter,
                "port_number": port,
            })
        if bad:
            continue

        links.append({"link_id": link.get("link_id") or "", "nodes": normalized_endpoints})
        sig = tuple(sorted(
            (ep["name"], ep["adapter_number"], ep["port_number"])
            for ep in normalized_endpoints
        ))
        link_signatures[sig] += 1

    if errors:
        raise RestoreError("拓扑 JSON 校验失败:\n  - " + "\n  - ".join(errors))

    # 补齐缺失的 adapter_numbers
    for node in nodes:
        if node["adapter_numbers"] is None:
            used = max_adapter.get(node["node_id"], 0) + 1
            node["adapter_numbers"] = max(1, used)
            warn(f"节点 {node['name']} 缺少 adapter_numbers，按链路推算为 {node['adapter_numbers']}")

    if unresolved_ports:
        warn(f"有 {len(unresolved_ports)} 个链路端点无法从端口表解析出 port_name，将保持为空"
             f"（部署以 adapter_number/port_number 为准）: {', '.join(unresolved_ports[:5])}"
             + (" ..." if len(unresolved_ports) > 5 else ""))

    # 提示重复连线（不阻止部署）
    duplicates = [sig for sig, cnt in link_signatures.items() if cnt > 1]
    if duplicates:
        warn(f"检测到 {len(duplicates)} 组端点完全相同的重复链路，请确认 JSON 是否正确")

    if profile_hits:
        info(f"已从 QEMU 参考导出补全 {len(profile_hits)} 种镜像的节点属性: {', '.join(sorted(profile_hits))}")

    source_project_name = data.get("project_name")
    return {
        "nodes": nodes,
        "links": links,
        "source_project_name": source_project_name if isinstance(source_project_name, str) else "",
    }


# ---------------------------------------------------------------------------
# 标准 GNS3 v3 API 的节点属性（GNS3 3.x 起，docker/qemu 专属字段必须放进 properties）
# ---------------------------------------------------------------------------

_DOCKER_V3_PROP_KEYS = (
    "environment", "start_command", "console_http_port", "console_http_path",
    "console_resolution", "extra_hosts", "extra_volumes", "memory", "cpus",
    "privileged", "usage", "mac_address",
)
_QEMU_V3_PROP_KEYS = (
    "hda_disk_interface",
    "hdb_disk_image", "hdb_disk_interface",
    "hdc_disk_image", "hdc_disk_interface",
    "hdd_disk_image", "hdd_disk_interface",
    "cdrom_image", "cdrom_interface", "cdrom2_image", "cdrom2_interface",
    "bios_image", "initrd", "kernel_image", "kernel_command_line",
    "boot_priority", "ram", "cpus", "maxcpus", "adapter_type", "mac_address",
    "replicate_network_connection_state", "create_config_disk", "tpm", "uefi",
    "on_close", "cpu_throttling", "process_priority", "options", "linked_clone",
    "platform", "usage",
)
# GNS3 QemuPlatform 枚举（3.x schemas/compute/qemu_nodes.py）
_QEMU_PLATFORMS = frozenset({
    "aarch64", "alpha", "arm", "cris", "i386", "lm32", "m68k", "microblaze",
    "microblazeel", "mips", "mips64", "mips64el", "mipsel", "moxie", "or32",
    "ppc", "ppc64", "ppcemb", "s390x", "sh4", "sh4eb", "sparc", "sparc64",
    "tricore", "unicore32", "x86_64", "xtensa", "xtensaeb",
})
DEFAULT_QEMU_PLATFORM = "x86_64"
DEFAULT_QEMU_DISK_INTERFACE = "ide"


def load_qemu_profile(json_path: str) -> dict:
    """从一份完整的 GNS3 导出 JSON 中提取 QEMU 节点属性模板（按磁盘镜像名索引）。

    精简格式导出的 qemu 节点只有 image，没有 ram/cpus/adapter_type/hda_disk_interface 等，
    直接用 GNS3 默认值（256MB/1 vCPU/e1000）可能无法启动设备。
    """
    try:
        with open(json_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RestoreError(f"找不到 QEMU 参考导出文件: {json_path}")
    except ValueError as exc:
        raise RestoreError(f"QEMU 参考导出不是合法 JSON: {exc}")

    profile = {}
    raw_nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(raw_nodes, list):
        raise RestoreError(f"QEMU 参考导出缺少 nodes 列表: {json_path}")
    for node in raw_nodes:
        if not isinstance(node, dict) or node.get("node_type") != "qemu":
            continue
        props = node.get("properties")
        if not isinstance(props, dict):
            continue
        image = props.get("hda_disk_image") or props.get("image") or node.get("image")
        if not isinstance(image, str) or not image:
            continue
        template = profile.setdefault(image, {})
        for key in _QEMU_V3_PROP_KEYS:
            if key in template:
                continue
            value = props.get(key)
            if value is None or value == "" or value == [] or value == {}:
                continue
            if key in ("ram", "cpus", "maxcpus") and isinstance(value, (int, float)) and value <= 0:
                continue
            template[key] = value
    return profile


def _build_v3_properties(node_type: str, image: str, adapters, props: dict) -> dict:
    """按 GNS3 v3 NodeCreate 的 schema 组装 properties 字典。

    GNS3 3.x 的 POST /v3/projects/{id}/nodes 只接受通用顶层字段
    (name/node_type/compute_id/x/y/console_type/...) 和 ``properties``；
    顶层多余的 image/adapters 会被忽略。docker/qemu 的专属字段必须放进
    properties，controller 才会在调用 compute 时展平转发。
    """
    props = props if isinstance(props, dict) else {}
    properties = {}
    if node_type == "docker":
        properties["image"] = image
        whitelist = _DOCKER_V3_PROP_KEYS
    elif node_type == "qemu":
        properties["hda_disk_image"] = image
        whitelist = _QEMU_V3_PROP_KEYS
    else:
        if image:
            properties["image"] = image
        whitelist = ()

    if isinstance(adapters, int) and adapters >= 0:
        properties["adapters"] = adapters

    for key in whitelist:
        if key not in props:
            continue
        value = props[key]
        if value is None or value == "" or value == [] or value == {}:
            continue
        if key in ("ram", "cpus", "maxcpus") and isinstance(value, (int, float)) and value <= 0:
            continue
        if key == "adapters":
            continue  # 统一由上面的 adapters 参数写入
        properties[key] = value

    if node_type == "qemu":
        # GNS3 3.x 建 qemu 节点时，platform/qemu_path 至少给一个：
        # 缺失 platform 时 compute 会拼出 qemu-system-None 并报
        # "QEMU binary 'qemu-system-None' cannot be found on the system"（HTTP 409）。
        platform = properties.get("platform")
        if platform not in _QEMU_PLATFORMS:
            if platform not in (None, ""):
                warn(f"qemu 镜像 {image} 的 platform={platform!r} 不在 GNS3 支持列表，改用默认 {DEFAULT_QEMU_PLATFORM}")
            properties["platform"] = DEFAULT_QEMU_PLATFORM
        # 未显式指定磁盘接口时 GNS3 默认 "none"，会导致 hda_disk_image 不挂载
        if properties.get("hda_disk_interface") in (None, "", "none"):
            properties["hda_disk_interface"] = DEFAULT_QEMU_DISK_INTERFACE
    return properties


def _clean_custom_adapters(raw) -> list:
    if not isinstance(raw, list):
        return []
    cleaned = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        number = item.get("adapter_number")
        if not _as_int(number):
            continue
        entry = {"adapter_number": int(number)}
        for key in ("port_name", "adapter_type", "mac_address"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                entry[key] = value
        cleaned.append(entry)
    return cleaned


# ---------------------------------------------------------------------------
# 部署 payload 构造
# ---------------------------------------------------------------------------

def build_deploy_payload(topo: dict, project_id: str) -> dict:
    """重新分配 node_id / link_id，并只提交后端允许的字段。"""
    old_to_new = {}
    nodes_out = []
    for node in topo["nodes"]:
        new_id = str(uuid.uuid4())
        old_to_new[node["node_id"]] = new_id
        nodes_out.append({
            "project_id": project_id,
            "node_id": new_id,
            "name": node["name"],
            "node_type": node["node_type"],
            "image": node["image"],
            "adapter_numbers": node["adapter_numbers"],
            "x": node["x"],
            "y": node["y"],
        })

    links_out = []
    for link in topo["links"]:
        endpoints = []
        for ep in link["nodes"]:
            endpoints.append({
                "node_id": old_to_new[ep["node_id"]],
                "name": ep["name"],
                "port_name": ep["port_name"],
                "adapter_number": ep["adapter_number"],
                "port_number": ep["port_number"],
            })
        links_out.append({"link_id": str(uuid.uuid4()), "nodes": endpoints})

    return {"nodes": nodes_out, "links": links_out}


def expected_link_signatures(payload: dict) -> Counter:
    result = Counter()
    for link in payload["links"]:
        sig = tuple(sorted(
            (ep["name"], ep["adapter_number"], ep["port_number"])
            for ep in link["nodes"]
        ))
        result[sig] += 1
    return result


# ---------------------------------------------------------------------------
# GNS3 HTTP 客户端
# ---------------------------------------------------------------------------

class GNS3Client:
    def __init__(self, host: str, api_port: int, app_port=None, username: str = "", password: str = "",
                 api_mode: str = "auto"):
        self.api_base = f"http://{host}:{api_port}"
        self.app_port = app_port if app_port and app_port != api_port else None
        # 默认只访问 api_port（3080）；仅显式指定 --app-port 时才启用第二个应用端口
        self.app_base = f"http://{host}:{app_port}" if self.app_port else self.api_base
        self.username = username
        self.password = password
        self.api_mode = api_mode          # auto / emulation / v3
        self.backend = "emulation"        # 当前实际使用的部署后端：emulation 或 v3
        self.probe_report = None
        self.token = None
        self.login_error = ""
        self.login_rejected = False
        # ProxyHandler({}) 显式禁用所有代理（含环境变量里的 HTTP_PROXY）
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # -- 认证辅助 -----------------------------------------------------------
    def _basic_auth_header(self):
        if not self.username:
            return None
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def _auth_variants(self):
        """依次尝试的认证方式：Bearer token → Basic → 匿名。

        部分 GNS3 后端的 /emulation、/application 接口只接受 Basic 认证
        （用户名/密码），不接受 v3 登录得到的 Bearer token，必须回退尝试。
        """
        variants = []
        if self.token:
            variants.append(("Bearer", f"Bearer {self.token}"))
        basic = self._basic_auth_header()
        if basic:
            variants.append(("Basic", basic))
        if not self.login_rejected:
            variants.append(("匿名", None))
        return variants

    # -- 基础发送 -----------------------------------------------------------
    def _send(self, method: str, url: str, body=None, token=None, timeout=60,
              authorization=None) -> Resp:
        headers = {"accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if authorization:
            headers["Authorization"] = authorization
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return Resp(resp.status, resp.read())
        except urllib.error.HTTPError as exc:
            return Resp(exc.code, exc.read())
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"{method} {url} 请求失败: {exc}")

    # -- v3 接口（优先 Bearer token，失败回退 Basic） ------------------------
    def login(self) -> bool:
        url = f"{self.api_base}/v3/access/users/authenticate"
        self.login_error = ""
        self.login_rejected = False
        try:
            resp = self._send("POST", url, body={
                "username": self.username,
                "password": self.password,
            }, timeout=10)
        except TransportError as exc:
            self.login_error = f"登录请求失败: {exc}"
            warn(f"GNS3 {self.login_error}")
            return False
        if 200 <= resp.status < 300:
            data = resp.json_or_empty()
            token = data.get("access_token") if isinstance(data, dict) else None
            if token:
                self.token = token
                info(f"GNS3 登录成功: 用户 {self.username}")
                return True
            self.login_error = f"登录响应中没有 access_token: {resp.text[:200]}"
            warn(f"GNS3 登录失败: {self.login_error}")
            return False
        if resp.status in (401, 403):
            self.login_rejected = True
            self.login_error = f"用户名或密码错误 (HTTP {resp.status})"
            warn(f"GNS3 登录失败: {self.login_error}")
            return False
        self.login_error = f"登录接口不可用 (HTTP {resp.status})"
        warn(f"GNS3 {self.login_error}，将尝试 Basic 认证: {resp.text[:200]}")
        return False

    def request_v3(self, method: str, path: str, body=None, timeout=60) -> Resp:
        url = f"{self.api_base}{path}"
        resp = self._send(method, url, body=body, token=self.token, timeout=timeout)
        if resp.status == 401 and self.username:
            # token 过期或缺失时重新登录一次；仍失败则回退 Basic 认证
            if not self.login_rejected and self.login():
                resp = self._send(method, url, body=body, token=self.token, timeout=timeout)
            if resp.status == 401:
                basic = self._basic_auth_header()
                if basic:
                    resp = self._send(method, url, body=body, authorization=basic,
                                      timeout=timeout)
        if resp.status == 401:
            raise RestoreError(
                f"v3 接口认证失败(401): {method} {url}。"
                "请检查 --username/--password（或环境变量 GNS3_USERNAME/GNS3_PASSWORD）是否正确"
            )
        if resp.status == 403:
            raise RestoreError(
                f"v3 接口无权限(403): {method} {url}（当前用户: {self.username}）"
            )
        return resp

    # -- /emulation、/application 接口（旧平台自定义后端；默认只访问 api_port） -----
    def request_auto(self, method: str, path: str, body=None, timeout=60) -> Resp:
        """在已配置的端口（默认仅 api_port=3080）上按 Bearer→Basic→匿名 依次尝试。

        全部失败时抛出 BackendUnavailableError，并在消息里列出每一次尝试的结果。
        （旧版只保留最后一次失败：3080 的真实原因会被 8000 的“连接被拒绝”覆盖，
        导致无法判断到底是接口不存在还是认证被拒。）
        """
        bases = [self.api_base]
        if self.app_base not in bases:
            bases.append(self.app_base)

        attempts = []
        last_resp = None
        last_exc_text = ""
        for base_index, base in enumerate(bases):
            url = f"{base}{path}"
            is_last_base = base_index == len(bases) - 1
            for auth_label, authorization in self._auth_variants():
                try:
                    resp = self._send(method, url, body=body, authorization=authorization,
                                      timeout=timeout)
                except TransportError as exc:
                    last_exc_text = str(exc)
                    attempts.append(f"{url} -> {_transport_reason(exc)}")
                    break  # 网络不通，换下一个 base
                last_resp = resp
                if resp.status in (401, 403):
                    attempts.append(f"{url} [{auth_label}] -> HTTP {resp.status}")
                    if not is_last_base:
                        break  # 当前端口有该路由但认证被拒，换下一个 base
                    continue  # 换下一种认证方式
                if resp.status in (404, 405) and not is_last_base:
                    attempts.append(f"{url} [{auth_label}] -> HTTP {resp.status}")
                    break  # 当前端口无此接口，换下一个 base
                return resp

        detail = last_resp.text[:300] if last_resp is not None else ""
        joined = "；".join(attempts) if attempts else "未知错误"
        hint = ""
        if self.login_rejected:
            hint = ("；登录用户名或密码被拒绝，请检查 --username/--password"
                    "（或环境变量 GNS3_USERNAME/GNS3_PASSWORD）")
        raise BackendUnavailableError(
            f"无法访问接口 {method} {path}: {joined} {detail}{hint}".strip()
        )

    # -- 后端探测与选择 ------------------------------------------------------
    def probe(self) -> dict:
        """只读探测服务器：端口连通性、v3 API、自定义 /emulation 后端（不创建任何资源）。"""
        bases = [self.api_base]
        if self.app_base not in bases:
            bases.append(self.app_base)

        ports = {}
        for base in bases:
            host_port = base.split("://", 1)[-1]
            hostname, _, port_text = host_port.rpartition(":")
            try:
                port = int(port_text)
                with socket.create_connection((hostname, port), timeout=3):
                    ports[base] = "open"
            except (OSError, ValueError) as exc:
                state = "closed（连接被拒绝）" if _is_refused(exc) else f"不可达（{exc}）"
                ports[base] = state

        report = {"api_base": self.api_base, "app_base": self.app_base,
                  "ports": ports, "v3_ok": False, "v3_info": "", "emulation": {}}

        try:
            resp = self.request_v3("GET", "/v3/projects", timeout=10)
            report["v3_ok"] = 200 <= resp.status < 300
            report["v3_info"] = f"HTTP {resp.status}"
        except RestoreError as exc:
            report["v3_info"] = str(exc)

        for base in bases:
            url = f"{base}/emulation/projects"
            attempts = []
            exists = False
            for auth_label, authorization in self._auth_variants():
                try:
                    resp = self._send("GET", url, authorization=authorization, timeout=10)
                except TransportError as exc:
                    attempts.append(f"{auth_label}: {_transport_reason(exc)}")
                    break
                attempts.append(f"{auth_label}: HTTP {resp.status}")
                if resp.status in (200, 405):
                    # 200=支持列表查询；405=路由存在但只允许 POST（FastAPI 典型表现）
                    exists = True
                    break
                if resp.status in (401, 403):
                    continue
                break
            report["emulation"][base] = {"exists": exists, "attempts": attempts}
        return report

    def select_backend(self, mode: str) -> str:
        """根据 --api-mode 与只读探测结果确定后端（emulation 或 v3）。"""
        self.api_mode = mode
        if mode == "v3":
            self.backend = "v3"
            info("部署接口: 标准 GNS3 v3 API（POST /v3/projects、/nodes、/links）")
            return "v3"

        report = self.probe()
        self.probe_report = report
        available = [b for b, item in report["emulation"].items() if item["exists"]]
        detail = "；".join(f"{b}: {' | '.join(item['attempts'])}"
                          for b, item in report["emulation"].items())
        if available:
            self.backend = "emulation"
            info(f"部署接口: 平台自定义后端（/emulation、/application）@{', '.join(available)}")
            return "emulation"
        if mode == "emulation":
            raise BackendUnavailableError(
                "自定义部署后端不可用（/emulation/projects 不存在、端口不可达或认证被拒）: "
                f"{detail}。可改用 --api-mode v3 走标准 GNS3 REST API 部署。"
            )
        self.backend = "v3"
        warn("未检测到自定义部署后端 /emulation，自动改用标准 GNS3 v3 REST API 部署")
        info(f"探测详情: {detail}")
        return "v3"

    def _use_v3_fallback(self, reason: str) -> None:
        warn(f"{reason}，改用标准 GNS3 v3 REST API 部署")
        self.backend = "v3"
        info("部署接口: 标准 GNS3 v3 API（POST /v3/projects、/nodes、/links）")

    def _resolve_compute_id(self) -> str:
        try:
            resp = self.request_v3("GET", "/v3/computes", timeout=20)
            if 200 <= resp.status < 300:
                data = resp.json()
                if isinstance(data, list):
                    ids = [c.get("compute_id") for c in data
                           if isinstance(c, dict) and isinstance(c.get("compute_id"), str)]
                    if "local" in ids:
                        return "local"
                    if ids:
                        return ids[0]
        except RestoreError as exc:
            warn(f"查询 compute 列表失败，按 local 处理: {exc}")
        return "local"

    def delete_project(self, project_id: str) -> None:
        base = f"/v3/projects/{project_id}"
        try:
            self.request_v3("POST", f"{base}/close", timeout=20)
        except RestoreError:
            pass
        resp = self.request_v3("DELETE", base, timeout=30)
        if not (200 <= resp.status < 300):
            raise RestoreError(f"删除项目失败: HTTP {resp.status} {resp.text[:200]}")

    # -- 业务封装 -----------------------------------------------------------
    def list_projects(self):
        resp = self.request_v3("GET", "/v3/projects", timeout=20)
        if not (200 <= resp.status < 300):
            raise RestoreError(f"获取项目列表失败: HTTP {resp.status} {resp.text[:200]}")
        data = resp.json()
        return data if isinstance(data, list) else []

    def find_project_by_name(self, name: str):
        for project in self.list_projects():
            if isinstance(project, dict) and project.get("name") == name:
                return project.get("project_id") or project.get("id") or ""
        return ""

    def create_project(self, name: str) -> str:
        if self.backend == "v3":
            return self._create_project_v3(name)

        payload_project_id = str(uuid.uuid4())
        try:
            resp = self.request_auto("POST", "/emulation/projects", body={
                "name": name,
                "project_id": payload_project_id,
            }, timeout=30)
        except BackendUnavailableError as exc:
            if self.api_mode == "auto":
                self._use_v3_fallback(f"自定义创建项目接口不可用（{exc}）")
                return self._create_project_v3(name)
            raise
        if resp.status in (404, 405):
            if self.api_mode == "auto":
                self._use_v3_fallback(f"自定义创建项目接口不存在（HTTP {resp.status}）")
                return self._create_project_v3(name)
            raise BackendUnavailableError(
                f"自定义创建项目接口不存在: POST /emulation/projects HTTP {resp.status} {resp.text[:200]}"
            )
        if resp.status == 422:
            raise RestoreError(f"创建项目校验失败(422): {resp.text[:500]}")
        if not (200 <= resp.status < 300):
            raise RestoreError(f"创建项目失败: HTTP {resp.status} {resp.text[:500]}")
        data = resp.json_or_empty()
        returned = data.get("project_id") if isinstance(data, dict) else None
        project_id = returned or payload_project_id
        if not returned:
            warn("创建项目接口未返回 project_id，使用本次提交的 project_id")
        return project_id

    def _create_project_v3(self, name: str) -> str:
        """标准 GNS3 REST API：POST /v3/projects {"name": ...}。"""
        resp = self.request_v3("POST", "/v3/projects", body={"name": name}, timeout=30)
        if resp.status == 409:
            existing = self.find_project_by_name(name)
            if existing:
                return existing
        if resp.status == 422:
            raise RestoreError(f"创建项目校验失败(422): {resp.text[:500]}")
        if not (200 <= resp.status < 300):
            raise RestoreError(f"创建项目失败(v3): HTTP {resp.status} {resp.text[:500]}")
        data = resp.json_or_empty()
        project_id = ""
        if isinstance(data, dict):
            project_id = data.get("project_id") or data.get("id") or ""
        if not isinstance(project_id, str) or not project_id:
            raise RestoreError(f"v3 创建项目成功但响应里没有 project_id: {resp.text[:300]}")
        return project_id

    def check_images(self, project_id: str, required_images):
        if self.backend == "v3":
            info("v3 部署模式跳过镜像预检查（节点创建时由服务器直接校验镜像是否存在）")
            return None
        path = f"/emulation/projects/{project_id}/images"
        try:
            resp = self.request_auto("GET", path, timeout=20)
        except RestoreError as exc:
            warn(f"无法获取项目可用镜像列表，跳过镜像检查: {exc}")
            return None
        if not (200 <= resp.status < 300):
            warn(f"获取项目可用镜像列表返回 HTTP {resp.status}，跳过镜像检查")
            return None
        data = resp.json()
        if not isinstance(data, list):
            return None
        available = {img for img in data if isinstance(img, str)}
        missing = sorted(set(required_images) - available)
        if missing:
            warn(f"以下镜像在目标项目中不存在，部署可能失败: {', '.join(missing)}")
        else:
            info(f"镜像检查通过: {', '.join(sorted(set(required_images)))}")
        return missing

    def deploy_topo(self, project_id: str, payload: dict, topo_nodes=None) -> None:
        if self.backend == "v3":
            self._deploy_topo_v3(project_id, payload, topo_nodes)
            return

        path = f"/application/projects/{project_id}/topo"
        try:
            resp = self.request_auto("POST", path, body=payload, timeout=180)
        except BackendUnavailableError as exc:
            if self.api_mode == "auto":
                self._use_v3_fallback(f"自定义拓扑部署接口不可用（{exc}）")
                self._deploy_topo_v3(project_id, payload, topo_nodes)
                return
            raise
        if resp.status in (404, 405) and self.api_mode == "auto":
            self._use_v3_fallback(f"自定义拓扑部署接口不存在（HTTP {resp.status}）")
            self._deploy_topo_v3(project_id, payload, topo_nodes)
            return
        if resp.status == 422:
            raise RestoreError(f"拓扑部署参数校验失败(422): {resp.text[:1000]}")
        if resp.status == 204:
            ok(f"拓扑部署成功（HTTP 204），共 {len(payload['nodes'])} 节点 / {len(payload['links'])} 链路")
            return
        if 200 <= resp.status < 300:
            ok(f"拓扑部署成功（HTTP {resp.status}）: {resp.text[:300] or '<empty>'}")
            return
        raise RestoreError(f"拓扑部署失败: HTTP {resp.status} {resp.text[:1000]}")

    @staticmethod
    def _v3_node_body(node: dict, topo_node: dict, compute_id: str) -> dict:
        """把导出的节点描述转成标准 GNS3 POST /v3/projects/{id}/nodes 请求体。

        GNS3 3.x 的 NodeCreate 只接受通用顶层字段 + properties 字典；
        docker 的 image/adapters、qemu 的 hda_disk_image/adapters 等
        必须放在 properties 里，否则会被 controller 丢弃（compute 报 422）。
        """
        node_type = node.get("node_type") or ""
        topo_node = topo_node if isinstance(topo_node, dict) else {}
        body = {
            "name": node["name"],
            "node_type": node_type,
            "compute_id": compute_id,
            "x": node.get("x", 0),
            "y": node.get("y", 0),
        }
        properties = dict(topo_node.get("v3_properties") or {})
        if not properties:
            # 兜底：没有经过 load_and_validate 的节点，重建最小可用 properties
            image = node.get("image") or ""
            if node_type == "docker":
                properties["image"] = image
            elif node_type == "qemu":
                properties["hda_disk_image"] = image
                properties["hda_disk_interface"] = DEFAULT_QEMU_DISK_INTERFACE
                properties["platform"] = DEFAULT_QEMU_PLATFORM
            elif image:
                properties["image"] = image
            adapters = node.get("adapter_numbers")
            if isinstance(adapters, int) and adapters >= 0:
                properties["adapters"] = adapters
        body["properties"] = properties

        console_type = topo_node.get("console_type")
        if isinstance(console_type, str) and console_type:
            body["console_type"] = console_type
        symbol = topo_node.get("symbol")
        if isinstance(symbol, str) and symbol:
            body["symbol"] = symbol
        custom_adapters = topo_node.get("custom_adapters")
        if isinstance(custom_adapters, list) and custom_adapters:
            body["custom_adapters"] = custom_adapters
        return body

    def _deploy_topo_v3(self, project_id: str, payload: dict, topo_nodes=None) -> None:
        """标准 GNS3 REST API 部署：逐个创建节点（得到服务器分配的 node_id），再逐条创建链路。"""
        base = f"/v3/projects/{project_id}"
        try:
            resp = self.request_v3("POST", f"{base}/open", timeout=60)
            if not (200 <= resp.status < 300) and resp.status not in (400, 404, 409):
                warn(f"打开项目返回 HTTP {resp.status}: {resp.text[:200]}（继续尝试创建节点）")
        except RestoreError as exc:
            warn(f"打开项目失败，继续尝试创建节点: {exc}")

        compute_id = self._resolve_compute_id()
        info(f"v3 部署：compute_id={compute_id}")
        topo_by_name = {n.get("name"): n for n in (topo_nodes or []) if isinstance(n, dict)}

        node_map = {}
        total_nodes = len(payload["nodes"])
        for idx, node in enumerate(payload["nodes"], 1):
            body = self._v3_node_body(node, topo_by_name.get(node["name"], {}), compute_id)
            resp = self.request_v3("POST", f"{base}/nodes", body=body, timeout=120)
            if not (200 <= resp.status < 300):
                raise RestoreError(
                    f"v3 创建节点失败（{idx}/{total_nodes} {node['name']}）: "
                    f"HTTP {resp.status} {resp.text[:500]}；请求体: "
                    f"{json.dumps(body, ensure_ascii=False)}"
                )
            data = resp.json_or_empty()
            new_id = data.get("node_id") if isinstance(data, dict) else None
            if not isinstance(new_id, str) or not new_id:
                raise RestoreError(
                    f"v3 创建节点 {node['name']} 成功但响应缺少 node_id: {resp.text[:300]}"
                )
            node_map[node["node_id"]] = new_id
            if idx == 1 or idx % 10 == 0 or idx == total_nodes:
                info(f"  已创建节点 {idx}/{total_nodes}: {node['name']}")

        total_links = len(payload["links"])
        for idx, link in enumerate(payload["links"], 1):
            endpoints = []
            for ep in link["nodes"]:
                mapped = node_map.get(ep["node_id"])
                if not mapped:
                    raise RestoreError(f"链路端点引用了未创建的节点: {ep.get('name')}")
                endpoints.append({
                    "node_id": mapped,
                    "adapter_number": ep["adapter_number"],
                    "port_number": ep["port_number"],
                })
            resp = self.request_v3(
                "POST", f"{base}/links",
                body={"nodes": endpoints, "filters": {}}, timeout=60,
            )
            if not (200 <= resp.status < 300):
                names = " <-> ".join(str(ep.get("name")) for ep in link["nodes"])
                raise RestoreError(
                    f"v3 创建链路失败（{idx}/{total_links} {names}）: "
                    f"HTTP {resp.status} {resp.text[:500]}"
                )
            if idx == 1 or idx % 20 == 0 or idx == total_links:
                info(f"  已创建链路 {idx}/{total_links}")
        ok(f"拓扑部署成功（v3 API），共 {total_nodes} 节点 / {total_links} 链路")

    def get_nodes(self, project_id: str):
        resp = self.request_v3("GET", f"/v3/projects/{project_id}/nodes", timeout=30)
        if not (200 <= resp.status < 300):
            raise RestoreError(f"获取节点列表失败: HTTP {resp.status} {resp.text[:200]}")
        data = resp.json()
        return data if isinstance(data, list) else []

    def get_links(self, project_id: str):
        resp = self.request_v3("GET", f"/v3/projects/{project_id}/links", timeout=30)
        if not (200 <= resp.status < 300):
            raise RestoreError(f"获取链路列表失败: HTTP {resp.status} {resp.text[:200]}")
        data = resp.json()
        return data if isinstance(data, list) else []

    def start_node(self, project_id: str, node_id: str) -> Resp:
        return self.request_v3(
            "POST", f"/v3/projects/{project_id}/nodes/{node_id}/start",
            timeout=180,
        )


# ---------------------------------------------------------------------------
# 校验与启动
# ---------------------------------------------------------------------------

def verify_topology(client: GNS3Client, project_id: str, payload: dict) -> bool:
    info("开始校验已部署的拓扑 ...")
    try:
        actual_nodes = client.get_nodes(project_id)
        actual_links = client.get_links(project_id)
    except RestoreError as exc:
        warn(f"无法通过 v3 API 校验拓扑（部署本身可能已成功）: {exc}")
        return False

    expected_names = {n["name"] for n in payload["nodes"]}
    actual_name_by_id = {
        n.get("node_id"): n.get("name", "")
        for n in actual_nodes if isinstance(n, dict)
    }
    actual_names = {n.get("name") for n in actual_nodes if isinstance(n, dict)}

    missing = sorted(expected_names - actual_names)
    extra = sorted(actual_names - expected_names)

    expected_sigs = expected_link_signatures(payload)
    actual_sigs = Counter()
    bad_links = 0
    for link in actual_links:
        if not isinstance(link, dict):
            continue
        endpoints = link.get("nodes")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            bad_links += 1
            continue
        sig_items = []
        for ep in endpoints:
            if not isinstance(ep, dict):
                bad_links += 1
                break
            name = actual_name_by_id.get(ep.get("node_id"), f"?{ep.get('node_id')}")
            sig_items.append((name, ep.get("adapter_number"), ep.get("port_number")))
        else:
            actual_sigs[tuple(sorted(sig_items))] += 1

    link_match = expected_sigs == actual_sigs and bad_links == 0
    nodes_ok = not missing and not extra

    info(f"节点: JSON {len(payload['nodes'])} 个 / GNS3 {len(actual_nodes)} 个")
    info(f"链路: JSON {len(payload['links'])} 条 / GNS3 {len(actual_links)} 条")
    if missing:
        err(f"GNS3 中缺少节点: {', '.join(missing)}")
    if extra:
        err(f"GNS3 中存在多余节点: {', '.join(extra)}")
    if not link_match:
        err(f"链路端口对应关系不一致（异常链路 {bad_links} 条）")
        only_expected = expected_sigs - actual_sigs
        only_actual = actual_sigs - expected_sigs
        for sig, cnt in list(only_expected.items())[:5]:
            err(f"  JSON 有而 GNS3 无: {sig} x{cnt}")
        for sig, cnt in list(only_actual.items())[:5]:
            err(f"  GNS3 有而 JSON 无: {sig} x{cnt}")

    if nodes_ok and link_match:
        ok("拓扑校验通过：节点名称与链路端口完全一致")
        return True
    return False


def start_all_nodes(client: GNS3Client, project_id: str, timeout: int, poll_interval: int = 5) -> bool:
    info("开始启动全部节点 ...")
    nodes = client.get_nodes(project_id)
    if not nodes:
        warn("项目中没有节点，跳过启动")
        return False

    to_start = [n for n in nodes if isinstance(n, dict) and n.get("status") != "started"]
    if not to_start:
        ok("全部节点已处于 started 状态")
        return True

    info(f"待启动节点 {len(to_start)}/{len(nodes)} 个，逐个下发启动请求 ...")
    failures = []
    for node in to_start:
        node_id = node.get("node_id")
        name = node.get("name", node_id)
        try:
            resp = client.start_node(project_id, node_id)
        except RestoreError as exc:
            failures.append((name, str(exc)))
            continue
        # 204 正常；409 表示已在启动/运行，可忽略；其他 2xx 也视作成功
        if 200 <= resp.status < 300 or resp.status == 409:
            info(f"  已下发启动: {name}")
        else:
            failures.append((name, f"HTTP {resp.status} {resp.text[:200]}"))

    if failures:
        err("以下节点启动请求失败:")
        for name, reason in failures:
            err(f"  - {name}: {reason}")

    deadline = time.time() + timeout
    last_progress = None
    while True:
        current = client.get_nodes(project_id)
        statuses = {n.get("name", n.get("node_id")): n.get("status", "unknown")
                    for n in current if isinstance(n, dict)}
        started = sum(1 for s in statuses.values() if s == "started")
        progress = (started, len(statuses))
        if progress != last_progress:
            info(f"  启动进度: {started}/{len(statuses)} started")
            last_progress = progress
        if statuses and started == len(statuses):
            ok("全部节点已启动 (started)")
            return True
        if time.time() >= deadline:
            pending = sorted(name for name, st in statuses.items() if st != "started")
            err(f"等待启动超时（{timeout}s），未启动节点: {', '.join(pending)}")
            return False
        time.sleep(poll_interval)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run_probe(args) -> int:
    """只读诊断：不创建项目、不改动服务器，打印各端口与接口的可用性。"""
    client = GNS3Client(args.host, args.api_port, args.app_port, args.username, args.password)
    server_desc = client.api_base
    if client.app_base != client.api_base:
        server_desc += f"（应用端口 {client.app_base}）"
    info(f"目标服务器: {server_desc}，用户: {client.username}")
    login_ok = client.login()
    if not login_ok:
        if client.login_error.startswith("登录请求失败"):
            err(f"无法连接 GNS3 v3 API: {client.login_error}")
            err("请检查 --host / --api-port 以及本机到服务器的网络/防火墙。")
            return 1
        warn(f"v3 登录未成功（{client.login_error}），仍继续只读探测")

    report = client.probe()
    print()
    info("端口连通性:")
    for base, state in report["ports"].items():
        info(f"  {base}: {state}")
    info(f"v3 API（GET /v3/projects）: {report['v3_info']}")
    info("自定义部署后端（GET /emulation/projects）:")
    for base, item in report["emulation"].items():
        state = "存在" if item["exists"] else "不存在/不可用"
        info(f"  {base}: {state}  [{' | '.join(item['attempts'])}]")
    print()

    available = [b for b, item in report["emulation"].items() if item["exists"]]
    if available:
        ok("结论: 服务器提供自定义 /emulation 后端，restore_topology.py 默认（auto）会直接使用它。")
        info(f"  可用端口: {', '.join(available)}")
        return 0
    if report["v3_ok"]:
        warn("结论: 服务器只有标准 v3 API，没有自定义 /emulation 后端。")
        info("  restore_topology.py 默认（--api-mode auto）会自动改用标准 v3 方式创建项目/节点/链路，")
        info("  只访问 --api-port（默认 3080），不再探测其它端口；也可以显式加 --api-mode v3。")
        info("  注意: restore_configs.py 的 /application/.../config/import 依赖该自定义后端，")
        info("        若服务器不存在该接口，配置导入需要另找该服务器支持的导入方式。")
        return 0
    err("结论: v3 API 也不可用，请检查 --host / --api-port / 账号密码。")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="从导出的拓扑 JSON 还原 topology 到 GNS3",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("topo_json", nargs="?", default="topo_data_replaced1.json",
                        help="拓扑 JSON 文件路径")
    parser.add_argument("--host", default=DEFAULT_HOST, help="GNS3 服务器地址")
    parser.add_argument("--api-port", type=int, default=DEFAULT_API_PORT,
                        help="GNS3 API 端口（默认 3080，所有 /v3 及自定义接口都走它）")
    parser.add_argument("--app-port", type=int, default=DEFAULT_APP_PORT,
                        help="旧平台自定义应用端口（默认不启用、不访问 8000；仅服务器另有 /emulation、/application 后端时指定）")
    parser.add_argument("--username", default=DEFAULT_USERNAME,
                        help="GNS3 登录用户名（默认取环境变量 GNS3_USERNAME，未设置时为 admin）")
    parser.add_argument("--password", default=DEFAULT_PASSWORD,
                        help="GNS3 登录密码（默认取环境变量 GNS3_PASSWORD，未设置时为 admin）")
    parser.add_argument("--api-mode", choices=("auto", "emulation", "v3"), default="auto",
                        help="部署后端: auto=先探测自定义 /emulation 后端、不可用则回退标准 v3 REST API；"
                             "emulation=只用自定义后端；v3=只用标准 GNS3 REST API")
    parser.add_argument("--probe", action="store_true",
                        help="只读诊断服务器：探测端口、v3 API、/emulation 后端是否可用，然后退出（不创建任何资源）")
    parser.add_argument("--qemu-profile", default=None,
                        help="参考用的完整 GNS3 导出 JSON（如 2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json）；"
                             "精简格式 JSON 的 qemu 节点会按磁盘镜像名从它补全 ram/cpus/adapter_type 等属性")
    parser.add_argument("--project-name", default=None,
                        help="新项目名称，默认 restored_<JSON文件名>")
    parser.add_argument("--reuse-existing", action="store_true",
                        help="项目已存在时复用该项目（默认遇到同名项目直接报错）")
    parser.add_argument("--allow-nonempty", action="store_true",
                        help="配合 --reuse-existing，允许向已有节点的项目继续部署")
    parser.add_argument("--start", action="store_true", help="部署完成后启动所有节点")
    parser.add_argument("--start-timeout", type=int, default=600,
                        help="等待所有节点启动完成的超时时间（秒）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只校验 JSON 并展示将要提交的内容，不访问 GNS3")
    args = parser.parse_args()

    if args.probe:
        return run_probe(args)

    try:
        qemu_profile = load_qemu_profile(args.qemu_profile) if args.qemu_profile else None
        topo = load_and_validate(args.topo_json, qemu_profile=qemu_profile)
    except RestoreError as exc:
        err(str(exc))
        return 1

    node_types = Counter(n["node_type"] for n in topo["nodes"])
    type_summary = ", ".join(f"{k} {v}" for k, v in sorted(node_types.items()))
    ok(f"JSON 校验通过: 节点 {len(topo['nodes'])} 个（{type_summary}），链路 {len(topo['links'])} 条")

    stem = args.topo_json.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.lower().endswith(".json"):
        stem = stem[:-5]
    if stem.endswith("_topology"):
        stem = stem[:-len("_topology")]
    source_project_name = topo.get("source_project_name") or ""
    if args.project_name:
        project_name = args.project_name
    elif source_project_name:
        project_name = f"restored_{source_project_name}"
    else:
        project_name = f"restored_{stem}"
    if source_project_name:
        info(f"检测到 GNS3 原始导出格式（原项目: {source_project_name}）")

    if args.dry_run:
        payload = build_deploy_payload(topo, "<NEW_PROJECT_ID>")
        info("dry-run 模式，不访问 GNS3")
        info(f"目标项目名: {project_name}")
        info("将提交节点预览:")
        for node in payload["nodes"][:3]:
            info("  " + json.dumps(node, ensure_ascii=False))
        if len(payload["nodes"]) > 3:
            info(f"  ... 其余 {len(payload['nodes']) - 3} 个节点省略")
        info("将提交链路预览:")
        for link in payload["links"][:2]:
            info("  " + json.dumps(link, ensure_ascii=False))
        if len(payload["links"]) > 2:
            info(f"  ... 其余 {len(payload['links']) - 2} 条链路省略")
        info("所有 node_id / link_id 将在正式运行时重新生成")
        return 0

    client = GNS3Client(args.host, args.api_port, args.app_port, args.username, args.password,
                        api_mode=args.api_mode)
    server_desc = client.api_base
    if client.app_base != client.api_base:
        server_desc += f"（应用端口 {client.app_base}）"
    info(f"目标服务器: {server_desc}，用户: {client.username}")

    if not client.login():
        if client.login_rejected:
            err(f"GNS3 登录失败: {client.login_error}。")
            err("请通过 --username/--password 或环境变量 GNS3_USERNAME/GNS3_PASSWORD 提供正确的账号密码。")
            return 1
        if client.login_error.startswith("登录请求失败"):
            err(f"无法连接 GNS3 服务器: {client.login_error}")
            err("请检查 --host / --api-port 以及网络连通性。")
            return 1
        warn(f"GNS3 登录未成功（{client.login_error}），将使用 Basic 认证或匿名方式继续尝试")

    # 0) 选择部署后端：平台自定义 /emulation 后端 或 标准 v3 REST API
    try:
        client.select_backend(args.api_mode)
    except BackendUnavailableError as exc:
        err(str(exc))
        err("可先运行 --probe 查看服务器实际开放的端口与接口。")
        return 1

    # 1) 项目检查 / 创建
    existing_id = ""
    try:
        existing_id = client.find_project_by_name(project_name)
    except RestoreError as exc:
        warn(f"无法检查同名项目: {exc}")

    if existing_id and not args.reuse_existing:
        err(f"已存在同名项目 '{project_name}' (project_id={existing_id})。")
        err("请更换 --project-name，或加 --reuse-existing 复用该项目。")
        return 1

    created_now = False
    if existing_id:
        if not args.allow_nonempty:
            try:
                existing_nodes = client.get_nodes(existing_id)
            except RestoreError as exc:
                warn(f"无法检查既有项目节点: {exc}")
                existing_nodes = []
            if existing_nodes:
                err(f"项目 '{project_name}' 中已有 {len(existing_nodes)} 个节点，继续部署会造成重复。")
                err("如确认要叠加部署，请追加 --allow-nonempty。")
                return 1
        project_id = existing_id
        ok(f"复用已有项目: {project_name} (project_id={project_id})")
    else:
        try:
            project_id = client.create_project(project_name)
        except RestoreError as exc:
            err(str(exc))
            return 1
        created_now = True
        ok(f"创建项目成功: {project_name} (project_id={project_id})")

    # 2) 镜像检查（非阻塞；v3 模式自动跳过）
    client.check_images(project_id, {n["image"] for n in topo["nodes"]})

    # 3) 构造 payload 并部署
    payload = build_deploy_payload(topo, project_id)
    try:
        client.deploy_topo(project_id, payload, topo["nodes"])
    except RestoreError as exc:
        err(str(exc))
        if created_now and args.api_mode == "auto":
            # 本次新建的项目部署失败（如服务器不支持某种节点类型）：清理掉，避免留下半成品
            try:
                client.delete_project(project_id)
                info(f"已清理本次创建但部署失败的项目: {project_name} (project_id={project_id})")
            except RestoreError as cleanup_exc:
                warn(f"清理项目失败（请到 GNS3 界面手动删除 '{project_name}'）: {cleanup_exc}")
        return 1

    # 4) 校验
    verified = verify_topology(client, project_id, payload)

    # 5) 启动节点（可选）
    started_ok = True
    if args.start:
        try:
            started_ok = start_all_nodes(client, project_id, args.start_timeout)
        except RestoreError as exc:
            err(f"启动节点失败: {exc}")
            started_ok = False

    print()
    ok(f"完成。项目: {project_name}")
    info(f"  project_id: {project_id}")
    if not verified:
        warn("拓扑校验未通过或未执行，请登录 GNS3 界面确认")
        return 2
    if args.start and not started_ok:
        err("部分节点未成功启动，请到 GNS3 界面查看节点详情")
        return 3
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        err("用户中断")
        sys.exit(130)
