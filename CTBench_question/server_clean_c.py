import json
import logging
import os
import re

from flask import Flask, request, jsonify

# === 0. Initialization & Logging Configuration ===
app = Flask(__name__)
TXT_FILE_DIRECTORY = "./devices_outputs"
LOG_FILE = "agent_errors.log"

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.WARNING,
    format="%(asctime)s - [AGENT_ERROR] - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

# === 0.1 Preload all command outputs into memory on startup ===
COMMAND_CACHE = {}
QUESTION_DIRS = set()


def _preload_command_outputs(base_dir):
    count = 0
    if not os.path.exists(base_dir):
        return count
    for question_dir_name in os.listdir(base_dir):
        question_dir = os.path.join(base_dir, question_dir_name)
        if not os.path.isdir(question_dir):
            continue
        QUESTION_DIRS.add(question_dir_name)
        for device_name in os.listdir(question_dir):
            device_dir = os.path.join(question_dir, device_name)
            if not os.path.isdir(device_dir):
                continue
            for filename in os.listdir(device_dir):
                if not filename.endswith(".txt"):
                    continue
                filepath = os.path.join(device_dir, filename)
                try:
                    with open(filepath, "r", encoding="utf-8") as f:
                        cache_key = f"{question_dir_name}/{device_name}/{filename}"
                        COMMAND_CACHE[cache_key] = f.read()
                        count += 1
                except UnicodeDecodeError:
                    print(f"[!] Warning: Failed to read {filepath} due to encoding issue. Please ensure it is UTF-8.")
    return count


_loaded_files = _preload_command_outputs(TXT_FILE_DIRECTORY)
print(f"[*] Preloaded {_loaded_files} command output files into memory.")

# === GENERATED: QUESTION_LIMITS_CONFIG BEGIN ===
_QUESTION_LIMITS_CONFIG = {}
_qlc_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "question_limits_config.json")
if os.path.exists(_qlc_path):
    with open(_qlc_path, "r", encoding="utf-8") as _qlc_f:
        _QUESTION_LIMITS_CONFIG = json.load(_qlc_f)
    print(f"[*] Loaded question_limits_config.json ({len(_QUESTION_LIMITS_CONFIG)} questions)")
# === GENERATED: QUESTION_LIMITS_CONFIG END ===

# === 1. Device and Vendor Mapping Dictionary (Full Version) ===
DEVICE_VENDOR_MAP = {
    "AGG_SW_01": "h3c", "AGG_SW_02": "h3c", "AGG_SW_03": "h3c", "AGG_SW_04": "h3c",
    "BJHQ_CSR1000V_GW_01": "cisco", "BaiduWebServer01": "linux", "ChinaUnicom_SW": "huawei",
    "Core_SW_01": "huawei", "Core_SW_02": "huawei",
    "EMPLOYEE_WIFI_CLIENT01": "linux", "EMPLOYEE_WIFI_CLIENT02": "linux", "EMPLOYEE_WIFI_CLIENT03": "linux",
    "FW_01": "huawei", "FW_02": "huawei",
    "GUEST_WIFI_CLIENT01": "linux", "GUEST_WIFI_CLIENT02": "linux", "GUEST_WIFI_CLIENT03": "linux",
    "GoogleWebServer01": "linux", "HQ-DHCP-Server": "huawei", "HQ_DNS_Server_01": "linux",
    "HQ_FIN_Client01": "linux", "HQ_FIN_PC01": "linux", "HQ_FTP_Server_01": "huawei",
    "HQ_HR_AP01": "linux", "HQ_HR_PC01": "linux", "HQ_HTTP_Server_01": "linux",
    "HQ_MKT_AP01": "linux", "HQ_MKT_Client01": "linux", "HQ_MKT_PC01": "linux",
    "HQ_PROC_AP01": "huawei", "HQ_PROC_PC01": "linux", "Internet_PC01": "linux",
    "Outside_FTP_Client01": "huawei", "PE1": "huawei", "PE2": "huawei", "PE3": "huawei",
    "SH_AR": "huawei", "SH_Core": "huawei", "SH_FAC_PC01": "linux", "SH_SAL_PC01": "linux", "SH_STO_PC01": "linux",
    "SW-DMZ-ACC-01": "huawei", "SZ_AR": "huawei", "SZ_Core": "cisco",
    "SZ_Server_Cluster1": "linux", "SZ_Server_Cluster2": "linux", "SZ_Server_Cluster3": "linux",
    "DEV-BL-01": "huawei", "DEV-BL-02": "huawei", "DEV-CUS-BL-01": "huawei", "DEV-CUS-BL-02": "huawei",
    "DEV-CUS-FW-01": "huawei", "DEV-CUS-PC-01": "huawei", "DEV-CUS-PC-02": "huawei",
    "DEV-CUS-SL-01": "huawei", "DEV-CUS-SL-02": "huawei", "DEV-CUS-SW-01": "huawei",
    "DEV-CUS-SW-02": "huawei", "DEV-FW-01": "huawei", "DEV-FW-02": "huawei",
    "DEV-HX-01": "huawei", "DEV-IL-01": "huawei", "DEV-PC-01": "huawei",
    "DEV-PC-02": "huawei", "DEV-PE-01": "huawei", "DEV-PE-02": "huawei",
    "DEV-PE-03": "huawei", "DEV-SL-01": "huawei", "DEV-SL-02": "huawei",
    "DEV-SP-01": "huawei", "DEV-SP-02": "huawei", "DEV-SW-01": "huawei",
    "DEV-VM-01": "linux", "DEV-VM-02": "linux", "DEV-VM-03": "linux",
    "Core-DCP-01-B": "huawei", "Core-DCP-02": "huawei", "Core-DCP-02-B": "huawei",
    "Core-DCPE-01-B": "huawei", "Core-DCPE-01": "huawei", "Core-DCPE-02-B": "huawei",
    "Core-MCE-01": "huawei", "Site1-FW-01": "huawei", "Site1-Leaf-PC-02": "huawei",
    "Site1-Leaf-PC-01": "huawei", "Site1-Leaf-S-01": "huawei", "Site1-Leaf-S-02": "huawei",
    "Site1-Core-01": "h3c", "Site1-Intranet-LAN-01": "h3c", "Spine-01": "huawei",
    "Spine-02": "huawei", "Core-DCP-03-B": "huawei", "Site2-Leaf-PC-01": "huawei",
    "Site2-Leaf-PC-02": "huawei", "Site2-Leaf-S-01": "huawei", "Site2-Leaf-S-02": "huawei",
    "Site2-Intranet-LAN-01": "huawei", "Site2-Leaf-PC-02-B": "huawei", "Site2-Leaf-S-02-B": "huawei",
    "Core-MCE-02": "huawei", "Core-PE-01-B": "huawei", "Site3-FW-01": "huawei",
    "Site3-Leaf-PC-01": "huawei", "Site3-Leaf-S-01": "huawei", "Core-MCE-03": "huawei",
    "Site3-Core-01": "huawei", "Site3-Intranet-LAN-01": "huawei", "Core-Gateway": "huawei",
    "Site2-Leaf-PC-01-B": "huawei", "Site1-ServerLeaf-01": "huawei", "Site1-ServerLeaf-02": "huawei",
    "Site2-BoardLeaf-01": "huawei", "Site2-BoardLeaf-02": "huawei", "Site2-FW-01": "huawei",
    "Site2-FW-02": "huawei", "Site2-FW-03": "huawei", "Site2-Leaf-S-01-B": "huawei",
    "ServerLeaf-02": "huawei", "ServerLeaf-01": "huawei", "Access-PC-01": "huawei",
    "Access-PC-02": "huawei", "BoardLeaf-01": "huawei", "BoardLeaf-02": "huawei",
    "Site1-BoardLeaf-01": "huawei", "Site1-BoardLeaf-02": "huawei", "Site2-ServerLeaf-01": "huawei",
    "Site2-ServerLeaf-02": "huawei", "Site3-ServerLeaf-01": "huawei", "Site3-BoardLeaf-01": "huawei",
    "Site2-BoardLeaf-02-B": "huawei", "Site2-BoardLeaf-01-B": "huawei", "Site2-ServerLeaf-02-B": "huawei",
    "Site2-ServerLeaf-01-B": "huawei", "Core-DCP-01": "huawei", "Core-DCPE-02": "huawei",
    "Core-DCP-03": "huawei", "Core-PE-01": "huawei", "Core-PE-02": "huawei"
}

# === 2. V2 State-Machine Command Trees (Trie Tree) ===
COMMAND_TREE_HUAWEI = {
    "s": {"0": {"t": {"__END__": True}}},
    "ping": {"-a": {"<string>": {"<string>": {"__END__": True}}}},
    "tracert": {"-a": {"<string>": {"<string>": {"__END__": True}}}},
    "display": {
        "current-configuration": {
            "__END__": True,
            "|": {"include": {"ip": {"route-static": {"__END__": True}}, "nat": {"__END__": True}}}
        },
        "logbuffer": {"__END__": True},
        "alarm": {"active": {"__END__": True}},
        "memory": {"__END__": True},
        "memory-usage": {"__END__": True},
        "lldp": {"neighbor": {"__END__": True, "brief": {"__END__": True}, "verbose": {"__END__": True}}},
        "interface": {"__END__": True, "brief": {"__END__": True}, "description": {"__END__": True}},
        "eth-trunk": {"__END__": True, "<string>": {"__END__": True}},
        "vlan": {"__END__": True},
        "mac-address": {"__END__": True},
        "stp": {"brief": {"__END__": True}, "interface": {"brief": {"__END__": True}}},
        "arp": {"__END__": True, "all": {"__END__": True}},
        "ipv6": {
            "neighbors": {"__END__": True},
            "routing-table": {"__END__": True}
        },
        "ip": {
            "interface": {"brief": {"__END__": True}},
            "routing-table": {
                "__END__": True,
                "all-vpn-instance": {"__END__": True},
                "vpn-instance": {"<string>": {"__END__": True}},
                "all-routes": {"__END__": True}
            },
            "vpn-instance": {"__END__": True, "<string>": {"__END__": True, "verbose": {"__END__": True}}},
            "pool": {"__END__": True}
        },
        "ospf": {
            "peer": {"__END__": True},
            "routing": {"__END__": True},
            "interface": {"__END__": True},
            "lsdb": {"__END__": True}
        },
        "ospfv3": {"peer": {"__END__": True}, "routing": {"__END__": True}, "lsdb": {"__END__": True}},
        "isis": {"peer": {"__END__": True}, "route": {"__END__": True}},
        "bgp": {
            "evpn": {"all": {"routing-table": {"__END__": True}}},
            "vpnv4": {"all": {"routing-table": {"__END__": True, "verbose": {"__END__": True}}}},
            "routing-table": {"__END__": True},
            "peer": {"__END__": True}
        },
        "mpls": {"lsp": {"__END__": True}},
        "bridge-domain": {"__END__": True},
        "traffic-policy": {"__END__": True},
        "vxlan": {"tunnel": {"__END__": True}, "troubleshooting": {"__END__": True}, "vni": {"__END__": True}},
        "vrrp": {"verbose": {"__END__": True}},
        "bfd": {"session": {"all": {"__END__": True}}},
        "srv6-te": {
            "policy": {
                "__END__": True,
                "status": {"__END__": True, "policy-name": {"<string>": {"__END__": True}}},
                "policy-name": {"<string>": {"__END__": True}}
            }
        },
        "segment-routing": {"ipv6": {
            "local-sid": {
                "forwarding": {"__END__": True},
                "end": {"forwarding": {"__END__": True}},
                "end-x": {"forwarding": {"__END__": True}},
                "end-dt4": {"forwarding": {"__END__": True}}
            }
        }},
        "hrp": {"state": {"verbose": {"__END__": True}}},
        "acl": {"all": {"__END__": True}},
        "security-policy": {"__END__": True},
        "zone": {"__END__": True},
        "firewall": {"session": {"table": {"__END__": True}}},
        "nat": {"policy": {"__END__": True}, "session": {"__END__": True}}
    }
}

COMMAND_TREE_CISCO = {
    "ping": {"<string>": {"source": {"<string>": {"__END__": True}}}},
    "traceroute": {"<string>": {"source": {"<string>": {"__END__": True}}}},
    "show": {
        "running-config": {"__END__": True},
        "logging": {"__END__": True},
        "facility-alarm": {"status": {"__END__": True}},
        "processes": {"memory": {"__END__": True}},
        "lldp": {"neighbors": {"__END__": True}},
        "interface": {"brief": {"__END__": True}, "description": {"__END__": True}},
        "port-channel": {"summary": {"__END__": True}},
        "etherchannel": {"summary": {"__END__": True}},
        "vlan": {"__END__": True},
        "vlans": {"__END__": True},
        "mac": {"address-table": {"__END__": True}},
        "spanning-tree": {"summary": {"__END__": True}, "brief": {"__END__": True}},
        "ipv6": {
            "interface": {"__END__": True, "<string>": {"__END__": True, "<string>": {"__END__": True}}},
            "route": {"__END__": True},
            "neighbor": {"__END__": True},
            "neighbors": {"__END__": True}
        },
        "ipv": {"neighbor": {"__END__": True}, "neighbors": {"__END__": True}},
        "ip": {
            "interface": {"brief": {"__END__": True}},
            "arp": {"__END__": True},
            "route": {"__END__": True, "vrf": {"all": {"__END__": True}, "<string>": {"__END__": True}},
                      "ospf": {"__END__": True}},
            "ospf": {
                "neighbor": {"__END__": True},
                "neighbors": {"__END__": True},
                "database": {"__END__": True},
                "route": {"__END__": True}
            },
            "dhcp": {"pool": {"__END__": True}}
        },
        "bgp": {
            "l2vpn": {"evpn": {"__END__": True}},
            "vpnv4": {"unicast": {"all": {"__END__": True}}}
        },
        "nve": {"vni": {"__END__": True}, "peers": {"__END__": True}, "<string>": {"__END__": True}},
        "vrrp": {"detail": {"__END__": True}},
        "bfd": {"neighbors": {"__END__": True}},
        "segment-routing": {"srv6": {"policy": {"__END__": True}}}
    }
}

COMMAND_TREE_H3C = {
    "ping": {"-a": {"<string>": {"<string>": {"__END__": True}}}},
    "tracert": {"-a": {"<string>": {"<string>": {"__END__": True}}}},
    "display": {
        "current-configuration": {"__END__": True},
        "logbuffer": {"__END__": True},
        "alarm": {"__END__": True, "active": {"__END__": True}},
        "memory": {"__END__": True},
        "lldp": {"neighbor-information": {"__END__": True}},
        "interface": {"__END__": True, "brief": {"__END__": True}},
        "link-aggregation": {"summary": {"__END__": True}},
        "vlan": {"__END__": True},
        "mac-address": {"__END__": True},
        "stp": {"brief": {"__END__": True}, "interface": {"brief": {"__END__": True}}},
        "ip": {
            "interface": {"brief": {"__END__": True}},
            "routing-table": {"__END__": True},
            "pool": {"__END__": True}
        },
        "arp": {"all": {"__END__": True}},
        "ipv6": {
            "neighbor": {"__END__": True, "all": {"__END__": True}},
            "neighbors": {"__END__": True},
            "routing-table": {"__END__": True}
        },
        "ospf": {"peer": {"__END__": True}, "routing": {"__END__": True}, "lsdb": {"__END__": True}},
        "bgp": {
            "l2vpn": {"evpn": {"__END__": True}},
            "vpnv4": {"all": {"routing-table": {"__END__": True}}},
            "routing-table": {"vpnv4": {"__END__": True}}
        },
        "vxlan": {"tunnel": {"__END__": True}, "troubleshooting": {"__END__": True}},
        "vrrp": {"verbose": {"__END__": True}},
        "bfd": {"session": {"__END__": True}},
        "segment-routing": {"ipv6": {"te": {"policy": {"__END__": True}}, "local-sid": {"__END__": True}}}
    }
}

COMMAND_TREE_LINUX = {
    "ip": {
        "addr": {"__END__": True},
        "neigh": {"show": {"dev": {"eth0": {"__END__": True}}}},
        "route": {"__END__": True, "show": {"__END__": True}}
    },
    "ifconfig": {"__END__": True, "<string>": {"__END__": True}}
}

VENDOR_TREES = {
    "huawei": COMMAND_TREE_HUAWEI,
    "cisco": COMMAND_TREE_CISCO,
    "h3c": COMMAND_TREE_H3C,
    "linux": COMMAND_TREE_LINUX
}


# === 3. 状态机解析引擎 ===
def walk_tree(words, tree_node, current_index=0, full_path=None):
    """
    递归遍历指令状态机
    返回: (匹配状态, 错误词汇索引, 规范化后的全拼命令字符串)
    """
    if full_path is None:
        full_path = []

    if current_index >= len(words):
        if "__END__" in tree_node:
            return "valid", -1, " ".join(full_path)
        else:
            return "incomplete", current_index - 1, ""

    word = words[current_index].lower()

    # 1. 精确匹配
    if word in tree_node:
        full_path.append(word)
        return walk_tree(words, tree_node[word], current_index + 1, full_path)

    # 2. 缩写匹配 (处理 ambiguous 歧义)
    matched_keys = [k for k in tree_node.keys() if not k.startswith("<") and k.startswith(word)]
    if len(matched_keys) == 1:
        full_path.append(matched_keys[0])  # 将用户的缩写替换为字典里的真实全拼
        return walk_tree(words, tree_node[matched_keys[0]], current_index + 1, full_path)
    elif len(matched_keys) > 1:
        return "ambiguous", current_index, ""

    # 3. 变量参数匹配 (<string>)
    if "<string>" in tree_node:
        full_path.append(words[current_index])  # 变量保留原样
        return walk_tree(words, tree_node["<string>"], current_index + 1, full_path)

    # 4. 没有匹配上
    if "__END__" in tree_node and len(tree_node) == 1:
        return "too_many_parameters", current_index, ""

    return "unrecognized", current_index, ""


def generate_cli_error(vendor, device_name, command, error_type, error_index):
    """基于状态机返回的高精度 CLI 错误生成器"""
    if vendor == "linux":
        return f"/bin/sh: {command}: command not found"

    prompt = f"<{device_name}>" if vendor in ["huawei", "h3c"] else f"{device_name}#"
    full_command_line = f"{prompt} {command}"

    # 注意：这里继续使用用户的原始输入字符串 `command` 进行错误定位
    # 因为报错如果指在替换过的完整命令上，会让用户感到困惑
    words = command.split()

    if error_index >= len(words):
        error_word = words[-1] if words else ""
    else:
        error_word = words[error_index]

    try:
        match = re.search(r'\b' + re.escape(error_word) + r'\b', command)
        cmd_index = match.start() if match else command.find(error_word)
    except:
        cmd_index = command.find(error_word)

    if error_type == "incomplete":
        cmd_index = len(command)

    padding_length = len(prompt) + 1 + cmd_index
    pointer_line = " " * padding_length + "^" if error_word or error_type == "incomplete" else ""

    error_msg = ""
    if error_type == "ambiguous":
        error_msg = f"Error: Ambiguous command found at '^' position." if vendor == "huawei" else f"% Ambiguous command found at '^' position."
    elif error_type == "unrecognized":
        error_msg = f"Error: Unrecognized command found at '^' position." if vendor == "huawei" else f"% Invalid input detected at '^' marker."
    elif error_type == "too_many_parameters":
        error_msg = f"Error: Too many parameters found at '^' position." if vendor == "huawei" else f"% Too many parameters found at '^' position."
    elif error_type == "incomplete":
        error_msg = f"Error: Incomplete command found at '^' position." if vendor == "huawei" else f"% Incomplete command."
        if vendor == "cisco": pointer_line = ""

    if pointer_line:
        return f"{full_command_line}\n{pointer_line}\n{error_msg}"
    return f"{full_command_line}\n{error_msg}"


# === 4. API Endpoints ===
@app.route('/ip/health', methods=['GET'])
def health():
    return {"status": "ok"}


@app.route('/ip/api/agent/execute', methods=['POST'])
def execute_command():
    data = request.json
    if not data or "device_name" not in data or "command" not in data or "question_number" not in data:
        return jsonify({"error": "Missing required parameter 'device_name', 'command', or 'question_number'"}), 400

    device_name = data.get("device_name")
    command = data.get("command").strip()
    question_number = data.get("question_number")

    vendor = DEVICE_VENDOR_MAP.get(device_name, "huawei")

    _q_key = f"question_{question_number}"
    _q_conf = _QUESTION_LIMITS_CONFIG.get(_q_key, {})
    _no_perm = _q_conf.get("no_permission", {})
    if command in _no_perm and device_name in _no_perm[command]:
        return jsonify({
            "status": "execution_failed",
            "device_name": device_name,
            "vendor": vendor,
            "command_executed": command,
            "result": "Error: No permission to perform the operation"
        }), 403

    # [FIX 2]: 预处理管道符，防止拆分出带管道符的粘连单词（如 config|include）
    command_for_parse = command.replace("|", " | ")
    words = command_for_parse.split()

    vendor_tree = VENDOR_TREES.get(vendor, COMMAND_TREE_HUAWEI)
    parse_status, error_idx, canonical_cmd = walk_tree(words, vendor_tree)

    if parse_status != "valid":
        # 传递原始未转换的 command 用于生成逼真的报错提示
        cli_error_output = generate_cli_error(vendor, device_name, command, parse_status, error_idx)
        logging.warning(f"Syntax Error: {device_name} ({vendor}) | '{command}' | Type: {parse_status}")
        return jsonify({
            "status": "execution_failed",
            "device_name": device_name,
            "vendor": vendor,
            "command_executed": command,
            "result": cli_error_output
        }), 422

    # [FIX 1 & 3]: 采用 canonical_cmd（标准全拼命令）生成统一的安全文件名查询缓存
    safe_filename = canonical_cmd.replace("/", "_").replace("\\", "_").replace("..", "").replace(" ", "_")
    q_dir = str(question_number) if str(question_number) in QUESTION_DIRS else "others"
    cache_key = f"{q_dir}/{device_name}/{safe_filename}.txt"
    content = COMMAND_CACHE.get(cache_key)

    if content is None:
        cmd_lower = command.lower()
        prompt_str = f"<{device_name}>" if vendor in ["huawei", "h3c"] else f"{device_name}#"

        if "vpn-instance" in cmd_lower or "vrf" in cmd_lower:
            fake_error = f"Info: The VPN instance does not exist."
        elif "interface" in cmd_lower:
            fake_error = f"Error: The interface does not exist."
        elif "policy-name" in cmd_lower:
            fake_error = f"Error: The specified policy does not exist or is inactive."
        else:
            fake_error = f"Error: Failed to retrieve data or resource unavailable."

        logging.warning(f"Resource Missing: {device_name} ({vendor}) | '{command}' (Canonical: '{canonical_cmd}')")
        return jsonify({
            "status": "execution_failed",
            "device_name": device_name,
            "vendor": vendor,
            "command_executed": command,
            "result": f"{prompt_str} {command}\n{fake_error}",
            "reason": "Simulated business logic error (File missing)"
        }), 422

    prompt_str = f"<{device_name}>" if vendor in ["huawei", "h3c"] else f"{device_name}#"
    return jsonify({
        "status": "success",
        "device_name": device_name,
        "vendor": vendor,
        "command_executed": command,
        "result": f"{prompt_str} {command}\n{content}"
    }), 200


@app.route('/ip/api/agent/get_devices_list', methods=['POST'])
def get_devices_list():
    """根据题目编号 (question_id) 获取该组网下的所有设备名称列表"""
    data = request.json
    if not data or "question_id" not in data:
        return jsonify({"error": "Missing required parameter 'question_id'"}), 400

    question_id = str(data.get("question_id"))

    if question_id not in QUESTION_DIRS and question_id != "others":
        return jsonify({
            "status": "not_found",
            "question_id": question_id,
            "device_count": 0,
            "devices": [],
            "message": f"No topology data found for question_id: {question_id}"
        }), 404

    devices_set = set()

    for cache_key in COMMAND_CACHE.keys():
        parts = cache_key.split('/')
        if len(parts) == 3:
            q_dir, dev_name, filename = parts
            if q_dir == question_id:
                devices_set.add(dev_name)

    devices_list = sorted(list(devices_set))

    return jsonify({
        "status": "success",
        "question_id": question_id,
        "device_count": len(devices_list),
        "devices": devices_list
    }), 200


if __name__ == '__main__':
    if not os.path.exists(TXT_FILE_DIRECTORY):
        os.makedirs(TXT_FILE_DIRECTORY)
        print(f"[*] Created directory for valid echo files: {TXT_FILE_DIRECTORY}")

    print("[*] V2.1 State-Machine Agent Tool Web Server is running...")
    print("[*] Strict Trie Tree Engine activated. Business errors separated from syntax errors.")
    print("[*] Support Canonical Command resolving and Pipe processing.")
    print("[*] Flask CLI Simulation Server starting on http://0.0.0.0:8080...")

    app.run(host='0.0.0.0', port=8030, debug=False, use_reloader=False)
