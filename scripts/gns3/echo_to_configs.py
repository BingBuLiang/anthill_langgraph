#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从设备回显数据（display current-configuration）提取配置，生成 GNS3 可导入的
.cfg 文件 / 根目录扁平 ZIP。

支持的输入形式（--echo-path 参数，位置参数）:
  1. replay 结构目录:    <root>/<设备名>/display_current-configuration.txt
                         （也兼容 display_current-configuration.txt / *.log 等命名）
  2. 扁平回显目录:       <root>/<设备名>.txt
                         或 <root>/<设备名>_display_current-configuration.txt
  3. 单个回显文本文件:   <设备名>.txt 或 .../<设备名>/display_current-configuration.txt
  4. JSON 回显目录/文件: 每个 JSON 含 "device_name" 与
                         "commands": {"display current-configuration": "..."}
                         （兼容 logs_extractor.py 读取的格式）

清理规则:
  - 去掉命令回显行（display current-configuration / show running-config）
  - 去掉提示符行（<Device>、[Device]）与时间戳行
  - 去掉分页残留（---- More ----）、ANSI 控制序列、退格等
  - 去掉空行
  - 从最后一个 return 处截断（其后内容视为提示符/垃圾）
  - 校验是否以 return 结尾，无 return 视为回显被截断（默认跳过，可加
    --allow-incomplete 保留；不推荐，配置可能不完整）

用法:
    python echo_to_configs.py net_22nodes/replay --output converted_cfgs
    python echo_to_configs.py net_22nodes/replay --output converted_cfgs \\
        --zip converted_cfgs.zip
    python echo_to_configs.py net_22nodes/replay --output converted_cfgs \\
        --allow-incomplete

退出码:
    0  全部回显解析成功
    1  参数/读取失败，或没有任何可用配置
    2  部分回显被跳过（如被截断），但已写出其余配置
"""

import argparse
import json
import os
import re
import sys
import zipfile

# ---------------------------------------------------------------------------
# 日志工具（与 restore_topology / restore_configs 风格一致）
# ---------------------------------------------------------------------------

def info(msg):
    print(f"[信息] {msg}")


def ok(msg):
    print(f"[成功] {msg}")


def warn(msg):
    print(f"[警告] {msg}")


def err(msg):
    print(f"[错误] {msg}", file=sys.stderr)


class EchoError(RuntimeError):
    """回显数据读取/解析中的可预期错误。"""


# ---------------------------------------------------------------------------
# 正则
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MORE_LINE_RE = re.compile(r"^[-<=\s]*More[-=>\s]*$", re.I)
_MORE_INLINE_RE = re.compile(r"[-<]{2,}\s*More\s*[-=>]{2,}", re.I)
_PROMPT_ONLY_RE = re.compile(r"^(?:<[^<>]+>|\[[^\[\]]+\])$")
_CMD_ECHO_RE = re.compile(
    r"^\s*(?:<[^<>]+>|\[[^\[\]]+\]|[^\s<>\[\]]+[#>])?\s*"
    r"(?:display\s+current-configuration|show\s+running-config)\b.*$",
    re.I,
)
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*$"
)
_DEVICE_LINE_RE = re.compile(r"^\s*(?:sysname|hostname)\s+(\S+)", re.I)


# ---------------------------------------------------------------------------
# 回显文本 → cfg
# ---------------------------------------------------------------------------

def extract_device_from_cfg(cfg_text: str) -> str:
    """从配置内容里取 sysname / hostname，取不到返回空串。"""
    for line in cfg_text.splitlines():
        m = _DEVICE_LINE_RE.match(line)
        if m:
            return m.group(1).strip("\"'")
    return ""


def extract_cfg_from_echo(text: str, expected_device: str = ""):
    """把一段 display current-configuration 回显清洗成 cfg 文本。

    返回 (cfg_text, fatal_issues, warnings)
      fatal_issues: 影响配置完整性的问题（如无 return 结尾）
      warnings:     仅需提醒的问题（如 sysname 与设备名不一致）
    """
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    text = _ANSI_RE.sub("", text)
    text = text.replace("\x08", "")  # 退格
    text = _CTRL_RE.sub("", text)

    lines = []
    for raw in text.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue
        stripped = line.strip()

        # 分页残留（整行 / 行内）
        if _MORE_LINE_RE.match(stripped):
            continue
        if "More" in line and _MORE_INLINE_RE.search(line):
            line = _MORE_INLINE_RE.sub("", line).rstrip()
            if not line.strip():
                continue
            stripped = line.strip()

        # 独立提示符
        if _PROMPT_ONLY_RE.match(stripped):
            continue
        # 提示符+命令回显（<Device>display current-configuration 等）
        if _CMD_ECHO_RE.match(line):
            continue
        # 裸提示符前缀 + 其它命令（例如 <Device>system-view），仅保留无提示符部分
        m_prompt = re.match(r"^\s*(?:<[^<>]+>|\[[^\[\]]+\])\s*(.+)$", line)
        if m_prompt:
            line = m_prompt.group(1).rstrip()
            stripped = line.strip()
            if not stripped or _CMD_ECHO_RE.match(line):
                continue

        # 时间戳行
        if _TIMESTAMP_RE.match(stripped):
            continue

        lines.append(line)

    fatal = []
    warnings = []

    # 以最后一个 return 截断；没有 return 视为回显不完整
    return_idx = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip().lower() == "return":
            return_idx = i
            break
    if return_idx is None:
        fatal.append("回显中未找到 return 结尾（可能被截断）")
    else:
        lines = lines[:return_idx + 1]

    # 去掉因截断残留的尾部垃圾（return 之前不应有空行，前面已删空行）
    if not lines:
        fatal.append("未提取到任何配置内容")

    device_in_cfg = ""
    for line in lines:
        m = _DEVICE_LINE_RE.match(line)
        if m:
            device_in_cfg = m.group(1).strip("\"'")
            break
    if not device_in_cfg:
        warnings.append("配置中未找到 sysname / hostname，无法核对设备名")
    elif expected_device and device_in_cfg != expected_device:
        warnings.append(f"配置中的设备名({device_in_cfg})与文件名/目录({expected_device})不一致")

    cfg_text = "\n".join(lines).rstrip() + "\n" if lines else "\n"
    return cfg_text, fatal, warnings


# ---------------------------------------------------------------------------
# 回显来源识别与收集
# ---------------------------------------------------------------------------

_GENERIC_DIRS = {"replay", "echo", "echoes", "回显", "config", "configs", "cfg", "cfgs"}


def _norm_name(name: str) -> str:
    return name.strip().lower().replace("-", "_").replace(" ", "_")


def _is_current_config_filename(filename: str) -> bool:
    norm = _norm_name(filename)
    if not norm.startswith("display_current_configuration"):
        return False
    return norm.endswith((".txt", ".log", ".text"))


def _device_hint_from_filename(filename: str) -> str:
    stem = os.path.splitext(os.path.basename(filename))[0]
    # 去掉 _display_current-configuration / display_current_configuration 等后缀
    cleaned = re.sub(
        r"(?i)[ _-]*display[ _-]*current[ _-]*configuration$", "", stem
    ).strip("_- ")
    norm = _norm_name(cleaned)
    if norm in ("", "current_configuration", "display_current_configuration"):
        return ""
    return cleaned


def read_text_auto(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _json_echo_entries(obj):
    """从 JSON 对象提取 [(device_name, echo_text)]（兼容 logs_extractor 格式）。"""
    items = obj if isinstance(obj, list) else [obj]
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        commands = item.get("commands")
        if not isinstance(commands, dict):
            continue
        device = item.get("device_name") or item.get("name") or ""
        device = device if isinstance(device, str) else ""
        for key, value in commands.items():
            if not isinstance(value, str) or not value.strip():
                continue
            if _norm_name(str(key)).replace("_", " ") == "display current configuration":
                out.append((device.strip(), value))
    return out


def _iter_json_echo_files(root: str):
    """扫描目录中的 JSON 回显文件，返回 [(device_hint, label, text)]。"""
    found = []
    for dp, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
        for fn in sorted(files):
            if not fn.lower().endswith(".json"):
                continue
            full = os.path.join(dp, fn)
            try:
                obj = json.loads(read_text_auto(full))
            except (OSError, ValueError):
                continue
            for device, text in _json_echo_entries(obj):
                hint = device or _device_hint_from_filename(fn)
                found.append((hint, full if not device else f"{full} [{device}]", text))
    return found


def _collect_dir_sources(root: str):
    """返回 [(device_hint, source_label, echo_text)]。"""
    sources = []

    # 1) 命名规范的 display_current-configuration 回显文件（replay 结构或扁平结构）
    named = []
    for dp, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
        for fn in sorted(files):
            if not _is_current_config_filename(fn):
                continue
            full = os.path.join(dp, fn)
            rel_parent = os.path.relpath(dp, root)
            if rel_parent == ".":
                hint = _device_hint_from_filename(fn)
            else:
                parent_name = os.path.basename(dp)
                fn_hint = _device_hint_from_filename(fn)
                if _norm_name(parent_name) in _GENERIC_DIRS and fn_hint:
                    hint = fn_hint
                else:
                    hint = parent_name
            named.append((hint, full))
    for hint, full in named:
        try:
            sources.append((hint, full, read_text_auto(full)))
        except OSError as exc:
            raise EchoError(f"读取回显文件失败: {full}: {exc}")

    if sources:
        return sources

    # 2) JSON 回显
    json_sources = _iter_json_echo_files(root)
    if json_sources:
        return json_sources

    # 3) 兜底：目录下任意 .txt/.log 都按回显文本尝试解析
    flat = []
    for dp, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
        for fn in sorted(files):
            if not fn.lower().endswith((".txt", ".log")):
                continue
            full = os.path.join(dp, fn)
            hint = _device_hint_from_filename(fn)
            if not hint:
                parent = os.path.basename(dp)
                if _norm_name(parent) not in _GENERIC_DIRS and dp != root:
                    hint = parent
            flat.append((hint, full))
    for hint, full in flat:
        try:
            sources.append((hint, full, read_text_auto(full)))
        except OSError as exc:
            raise EchoError(f"读取回显文件失败: {full}: {exc}")
    return sources


def _collect_single_file_sources(path: str):
    if path.lower().endswith(".zip"):
        raise EchoError("暂不支持直接解析回显 ZIP，请先解压为目录后再转换")

    if path.lower().endswith(".json"):
        try:
            obj = json.loads(read_text_auto(path))
        except (OSError, ValueError) as exc:
            raise EchoError(f"JSON 文件解析失败: {path}: {exc}")
        entries = _json_echo_entries(obj)
        if not entries:
            raise EchoError(
                f"JSON 中没有可用的回显: {path}（需要 device_name + "
                "commands['display current-configuration']）"
            )
        return [
            (dev or _device_hint_from_filename(os.path.basename(path)),
             f"{path}" + (f" [{dev}]" if dev else ""), text)
            for dev, text in entries
        ]

    hint = _device_hint_from_filename(os.path.basename(path))
    if not hint:
        parent = os.path.basename(os.path.dirname(os.path.abspath(path)))
        if _norm_name(parent) not in _GENERIC_DIRS:
            hint = parent
    try:
        text = read_text_auto(path)
    except OSError as exc:
        raise EchoError(f"读取回显文件失败: {path}: {exc}")
    return [(hint, path, text)]


def collect_echo_configs(path: str, allow_incomplete: bool = False):
    """收集回显数据并转换为 cfg。

    返回 (entries, issues):
      entries: {设备名: cfg 原始字节}
      issues:  [{"device", "source", "message", "skipped"}]
    """
    if not os.path.exists(path):
        raise EchoError(f"回显路径不存在: {path}")
    if os.path.isfile(path):
        sources = _collect_single_file_sources(path)
    else:
        sources = _collect_dir_sources(path)

    if not sources:
        raise EchoError(
            f"未在 {path} 中找到回显数据（需要 display current-configuration 回显文本或 JSON 回显）"
        )

    entries = {}
    issues = []
    for hint, label, text in sources:
        cfg_text, fatal, warnings = extract_cfg_from_echo(text, expected_device=hint)
        device = hint or extract_device_from_cfg(cfg_text)
        if not device:
            issues.append({
                "device": "", "source": label,
                "message": "无法确定设备名（文件名/目录/sysname 均缺失），已跳过",
                "skipped": True,
            })
            continue
        if not _safe_device_name(device):
            issues.append({
                "device": device, "source": label,
                "message": "设备名包含非法路径字符，已跳过",
                "skipped": True,
            })
            continue
        for msg in warnings:
            issues.append({
                "device": device, "source": label, "message": msg, "skipped": False,
            })
        if fatal:
            msg = "；".join(fatal)
            if allow_incomplete and cfg_text.strip():
                issues.append({
                    "device": device, "source": label,
                    "message": msg + "（按 --allow-incomplete 保留，配置可能不完整）",
                    "skipped": False,
                })
            else:
                issues.append({
                    "device": device, "source": label,
                    "message": msg + "，已跳过", "skipped": True,
                })
                continue
        if device in entries:
            raise EchoError(f"回显配置重名: 设备 '{device}' 对应多个回显文件（后者: {label}）")
        entries[device] = cfg_text.encode("utf-8")
    return entries, issues


def _safe_device_name(name: str) -> bool:
    bad = ("/", "\\", "..")
    return bool(name) and not any(b in name for b in bad) and ":" not in name


def format_issue(issue: dict) -> str:
    dev = issue.get("device") or "(未知设备)"
    return f"{dev}: {issue.get('message', '')}  [来源: {issue.get('source', '')}]"


# ---------------------------------------------------------------------------
# 写出
# ---------------------------------------------------------------------------

def build_flat_zip(entries: dict) -> bytes:
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for device in sorted(entries):
            zf.writestr(f"{device}.cfg", entries[device])
    return buf.getvalue()


def write_configs(entries: dict, output_dir: str, zip_path: str = "") -> None:
    os.makedirs(output_dir, exist_ok=True)
    existing = {
        fn[:-4] for fn in os.listdir(output_dir)
        if fn.lower().endswith(".cfg") and os.path.isfile(os.path.join(output_dir, fn))
    }
    stale = sorted(existing - set(entries))
    if stale:
        warn(f"输出目录中已有 {len(stale)} 个本次未生成的旧 .cfg，后续打包上传前请留意/清理: "
             f"{', '.join(stale[:10])}" + (" ..." if len(stale) > 10 else ""))
    for device in sorted(entries):
        path = os.path.join(output_dir, f"{device}.cfg")
        with open(path, "wb") as f:
            f.write(entries[device])
    if zip_path:
        parent = os.path.dirname(os.path.abspath(zip_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(zip_path, "wb") as f:
            f.write(build_flat_zip(entries))
        ok(f"已生成扁平 ZIP: {zip_path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="从设备回显（display current-configuration）提取配置并生成 GNS3 可导入的 cfg / 扁平 ZIP",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("echo_path", help="回显数据来源：replay 目录 / 扁平回显目录 / 单个回显文件 / JSON 回显")
    parser.add_argument("--output", "-o", required=True, help="输出 cfg 目录")
    parser.add_argument("--zip", default=None, help="可选：同时输出扁平 ZIP 文件路径")
    parser.add_argument("--allow-incomplete", action="store_true",
                        help="保留没有 return 结尾的回显（可能被截断，不推荐）")
    parser.add_argument("--dry-run", action="store_true", help="只解析并打印报告，不写文件")
    args = parser.parse_args()

    try:
        entries, issues = collect_echo_configs(args.echo_path, allow_incomplete=args.allow_incomplete)
    except EchoError as exc:
        err(str(exc))
        return 1

    for issue in issues:
        if issue.get("skipped"):
            warn("已跳过回显 " + format_issue(issue))
        else:
            warn("回显提示 " + format_issue(issue))

    if issues:
        skipped = sum(1 for i in issues if i.get("skipped"))
        info(f"回显解析: 成功 {len(entries)} 个设备，跳过 {skipped} 个，提示 {len(issues) - skipped} 条")

    if not entries:
        err("没有任何可用的回显配置（所有回显均解析失败或被跳过）")
        return 1

    if args.dry_run:
        info("dry-run 模式，不写文件；可用设备: " + ", ".join(sorted(entries)))
        return 2 if any(i.get("skipped") for i in issues) else 0

    try:
        write_configs(entries, args.output, args.zip or "")
    except OSError as exc:
        err(f"写出配置失败: {exc}")
        return 1

    ok(f"已写出 {len(entries)} 个 cfg 到: {args.output}")
    info("下一步可用 restore_configs.py 导入，例如:")
    info(f'  python restore_configs.py --configs "{args.output}" --project-name <项目名> --start')
    return 2 if any(i.get("skipped") for i in issues) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        err("用户中断")
        sys.exit(130)
