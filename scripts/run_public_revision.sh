#!/usr/bin/env bash
# public_revision 公开 RCA 批量/单题测试入口（WSL / Linux）。
#
# 每题流程：准备运行视图 → 自动起 replay server → DSH + Workspace 诊断（付费）
# → 追加一行到 results.csv → 自动进入下一题。所有产物按会话目录归档。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-$ROOT/.venv/bin/python}"

usage() {
  cat <<'EOF'
用法:
  bash scripts/run_public_revision.sh [题号选择器]

题号选择器:
  （留空）   单题，默认第 1 题
  5          单题，第 5 题
  1-20       范围，第 1~20 题（按顺序逐题跑）
  all        全部公开 RCA 题（共 99 题）
  random     随机抽取 20 题：单根因和多根因各 10 题
  random=N   随机抽取 N 题；偶数平分，奇数时多根因多 1 题
  1,3,5-7    逗号混写（可选）

每题流程:
  .venv/bin/python scripts/run_public_revision.py --question N --serve --run-dir <run-dir>
  · 使用 --runtime dsh（付费），每题独立保存 workspace/、sessions/、sdk/ 和 dsh.jsonl
  · 运行目录命名为 YYYYMMDD-HHmmss-Q<N>（同 ctbench 命名），不同题目各自独立文件夹
  · 结束后追加一行到 results.csv：题目编号,诊断结果,开始时间,结束时间,case_id,agent_trajectory
  · 诊断结果取 rendered_answer；多个根因换行时用 " | " 连接为一行
  · 完整终端输出保存为 <run-dir>.log

输出目录（每次运行一个会话目录）:
  ./.anthill_runs/session-YYYYMMDD-HHMMSS/
    results.csv                 6 列：题目编号,诊断结果,开始时间,结束时间,case_id,agent_trajectory
    session.log                 进度日志（开始/结束/耗时/结果摘要）
    YYYYMMDD-HHmmss-Q<N>/       该题运行目录（sdk/、state.sqlite3、结果 JSON、轨迹等）
    YYYYMMDD-HHmmss-Q<N>.log    该题完整 stdout+stderr

可选环境变量:
  QUESTION_TIMEOUT    每题超时秒数（默认 900；0 表示不限制）
  SESSION_DIR         指定会话输出目录（已有目录可继续追加 CSV，方便断点续跑）
  ANTHILL_BASE        包含 public_revision 的目录
  ANTHILL_DOTENV      指定诊断配置文件
  SERVER              replay server 地址（默认 http://127.0.0.1:8030）

示例:
  bash scripts/run_public_revision.sh                 # 仅第 1 题
  bash scripts/run_public_revision.sh 7               # 仅第 7 题
  bash scripts/run_public_revision.sh 1-10            # 第 1~10 题
  bash scripts/run_public_revision.sh all             # 全部 99 题
  bash scripts/run_public_revision.sh random          # 随机抽取单根因和多根因各 10 题
  bash scripts/run_public_revision.sh random=21       # 随机抽取 21 题：单根因 10 题、多根因 11 题

看进度:
  tail -f ./.anthill_runs/session-*/session.log
  （离线 probe 仍可直接用 .venv/bin/python scripts/run_public_revision.py --help）
EOF
}

log() {
  local line="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  if [[ -n "${SESSION_LOG:-}" ]]; then
    printf '%s\n' "$line" | tee -a "$SESSION_LOG"
  else
    printf '%s\n' "$line"
  fi
}

rca_numbers() {
  "$PY" - <<'PY'
import json

from scripts.run_public_revision import INDEX

with INDEX.open(encoding="utf-8") as f:
    data = json.load(f)
nums = sorted(q["question_number"] for q in data["questions"] if q["task_type"] == "RCA")
print(" ".join(str(n) for n in nums))
PY
}

random_rca_numbers() {
  "$PY" - "${1:-20}" <<'PY'
import json
import random
import sys
from scripts.run_public_revision import PUBLIC

requested = int(sys.argv[1])
if requested < 1:
    raise SystemExit("随机抽样数量必须是正整数")

single_count = requested // 2
multiple_count = requested - single_count
base = PUBLIC
index = json.loads((base / "index.json").read_text(encoding="utf-8"))
single_root_cause = []
multiple_root_causes = []
for question in index["questions"]:
    if question["task_type"] != "RCA":
        continue
    detail_path = base / question["question_json"]
    detail = json.loads(detail_path.read_text(encoding="utf-8"))
    labels = detail.get("data_labels") or {}
    is_multiple = labels.get("has_multiple_root_causes")
    if is_multiple is None:
        is_multiple = labels.get("root_cause_count", 1) > 1
    if is_multiple:
        multiple_root_causes.append(question["question_number"])
    else:
        single_root_cause.append(question["question_number"])

required = ((single_root_cause, single_count, "单根因"), (multiple_root_causes, multiple_count, "多根因"))
for candidates, count, label in required:
    if len(candidates) < count:
        raise SystemExit(f"{label}题目不足：需要 {count} 题，实际仅 {len(candidates)} 题")

selected = random.sample(single_root_cause, single_count) + random.sample(multiple_root_causes, multiple_count)
random.shuffle(selected)
print(*selected, sep="\n")
PY
}

parse_selection() {
  local spec="$1"
  local random_count=""
  if [[ "$spec" == "random" || "$spec" == "RANDOM" ]]; then
    random_count=20
  elif [[ "$spec" == random=* ]]; then
    if [[ "$spec" =~ ^random=([0-9]+)$ ]]; then
      random_count="${BASH_REMATCH[1]}"
    else
      echo "随机抽样数量无效: ${spec#random=}" >&2
      return 2
    fi
  fi
  if [[ -n "$random_count" ]]; then
    if ! random_rca_numbers "$random_count"; then
      echo "随机抽取公开 RCA 题号失败" >&2
      return 2
    fi
    return 0
  fi
  if [[ "$spec" == "all" || "$spec" == "ALL" ]]; then
    local all
    if ! all="$(rca_numbers)"; then
      echo "读取 public/index.json 的 RCA 题号失败" >&2
      return 2
    fi
    printf '%s\n' $all
    return 0
  fi

  local cleaned="${spec//,/ }"
  local token a b i
  local -a raw=()
  for token in $cleaned; do
    if [[ "$token" =~ ^[0-9]+$ ]]; then
      raw+=("$((10#$token))")
    elif [[ "$token" =~ ^([0-9]+)-([0-9]+)$ ]]; then
      a=$((10#${BASH_REMATCH[1]}))
      b=$((10#${BASH_REMATCH[2]}))
      if (( a < 1 || a > b )); then
        echo "范围无效: $token" >&2
        return 2
      fi
      for ((i = a; i <= b; i++)); do raw+=("$i"); done
    else
      echo "无法识别的题号选择器: $token（支持: 题号 / 起-止 / 逗号组合 / all）" >&2
      return 2
    fi
  done

  local -a seen=()
  for token in "${raw[@]}"; do
    if [[ -z "${seen[$token]:-}" ]]; then
      seen[$token]=1
      echo "$token"
    fi
  done
}

validate_numbers() {
  "$PY" - "$@" <<'PY'
import json
import sys

numbers = [int(x) for x in sys.argv[1:]]
from scripts.run_public_revision import INDEX

with INDEX.open(encoding="utf-8") as f:
    data = json.load(f)
valid = {q["question_number"] for q in data["questions"] if q["task_type"] == "RCA"}
bad = [n for n in numbers if n not in valid]
if bad:
    print("不属于公开 RCA 题号: " + ", ".join(str(n) for n in bad), file=sys.stderr)
    raise SystemExit(1)
PY
}

record_result() {
  local csv="$1" num="$2" run_dir="$3" exit_code="$4" start="$5" end="$6"
  "$PY" - "$csv" "$num" "$run_dir" "$exit_code" "$start" "$end" <<'PY'
import csv
import json
import sys
from pathlib import Path

def flatten_answer(answer: str) -> str:
    """多个根因会分多行输出，统一把换行折成一行（用 " | " 分隔）。"""
    lines = answer.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return " | ".join(line.strip() for line in lines if line.strip())

csv_path, num, run_dir, exit_code, start, end = sys.argv[1:7]
run_path = Path(run_dir)
result_path = run_path / f"{run_path.name}.json"

status_code = int(exit_code)
if (status_code == 124 or status_code >= 128) and (run_path / "state.sqlite3").is_file():
    from scripts.run_ctbench import recover_interrupted_run

    reason = "QUESTION_TIMEOUT" if status_code == 124 else f"PROCESS_EXIT_{status_code}"
    try:
        recover_interrupted_run(run_path, reason)
    except Exception as error:
        print(f"ctbench: interrupted run recovery failed: {error}", file=sys.stderr)

answer = None
presentation_error = None
case_id = ""
trajectory = ""
try:
    data = json.loads(result_path.read_text(encoding="utf-8"))
except (OSError, ValueError):
    result = f"无诊断结果（无结果文件，exit={exit_code}）"
    summary = result
    ok = False
else:
    case_id = str(data.get("case_id") or "")
    trace_path = run_path / "multi_agent_trace.json"
    trajectory = str(trace_path.resolve()) if trace_path.is_file() else ""
    status = data.get("status")
    decision = data.get("diagnostic_decision")
    answer = data.get("rendered_answer")
    presentation_error = data.get("presentation_error")
    if decision in {"complete", "partial"} and answer:
        result = flatten_answer(answer) or answer.strip()
        summary = f"case_id={case_id} status={status} decision={decision}（诊断答案已写入 CSV）"
        ok = True
    else:
        note = f"status={status} decision={decision}"
        if presentation_error:
            note += " presentation_error"
        result = f"无诊断结果（{note}）"
        summary = (f"case_id={case_id} " if case_id else "") + result
        ok = False

with open(csv_path, "a", encoding="utf-8", newline="") as f:
    csv.writer(f).writerow([num, result, start, end, case_id, trajectory])

print(summary)
raise SystemExit(0 if ok else 3)
PY
}

# macOS 自带 Bash 没有 GNU timeout。独立进程组只覆盖本题及其子进程。
run_question() {
  if [[ "$QUESTION_TIMEOUT" == 0 ]]; then
    "$@"
    return $?
  fi
  "$PY" - "$QUESTION_TIMEOUT" "$@" <<'PY'
import os
import signal
import subprocess
import sys

proc = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    status = proc.wait(timeout=int(sys.argv[1]))
except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
    status = 124 if isinstance(exc, subprocess.TimeoutExpired) else 130
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()
sys.exit(status if status >= 0 else 128 - status)
PY
}

main() {
  local selector="${1:-1}" mode="${2:-local}"
  case "$selector" in
    -h | --help)
      usage
      return 0
      ;;
  esac

  if ! command -v "$PY" >/dev/null 2>&1; then
    echo "找不到可执行的解释器: $PY" >&2
    echo "请先执行 bash scripts/setup_env.sh。" >&2
    return 1
  fi

  local runs_dir="$PWD/.anthill_runs"
  cd "$ROOT" || return 1

  umask 077
  export PYTHONPATH="$ROOT/src:$ROOT${PYTHONPATH:+:$PYTHONPATH}"
  local selected
  if ! selected="$(parse_selection "$selector")"; then
    return 2
  fi
  local -a numbers=()
  local number
  while IFS= read -r number; do
    [[ -n "$number" ]] && numbers+=("$number")
  done <<<"$selected"
  if ((${#numbers[@]} == 0)); then
    echo "没有可运行的题号" >&2
    return 2
  fi
  if ! validate_numbers "${numbers[@]}"; then
    return 2
  fi

  QUESTION_TIMEOUT="${QUESTION_TIMEOUT:-900}"
  if [[ ! "$QUESTION_TIMEOUT" =~ ^[0-9]+$ ]]; then
    echo "QUESTION_TIMEOUT 必须是非负整数秒: $QUESTION_TIMEOUT" >&2
    return 2
  fi
  local custom_dsh="${DSH_BIN:-}"
  if [[ -f .workspace/activate ]]; then
    source .workspace/activate || return 1
    if [[ -n "$custom_dsh" ]]; then export DSH_BIN="$custom_dsh"; fi
  fi
  "$PY" - "$mode" "${SERVER:-http://127.0.0.1:8030}" <<'PY' || return 1
import os
import shutil
import sys
from pathlib import Path

from scripts.run_public_revision import DOTENV, health_ok
from anthill.entrypoints.pipeline import diagnosis_enabled, load_pipeline_config

mode, server = sys.argv[1:]
if mode == "external" and not health_ok(server):
    sys.exit(f"{server} 未就绪，请先运行 bash scripts/run_public_revision_mac.sh --serve")
if mode == "local" and health_ok(server):
    sys.exit(f"{server} 已有回放服务，请用 SERVER 指定空闲端口")
config = load_pipeline_config(Path(os.environ.get("ANTHILL_DOTENV") or DOTENV))
if not diagnosis_enabled(config):
    sys.exit("ANTHILL_DIAGNOSE 已关闭，未启动诊断")
if not config.get("OPENAI_API_KEY") or (config.get("OPENAI_BASE_URL") or "").rstrip("/") != "https://api.deepseek.com":
    sys.exit("请配置 OPENAI_API_KEY 和 OPENAI_BASE_URL=https://api.deepseek.com")
if not shutil.which(config.get("DSH_BIN") or "") or not shutil.which("node"):
    sys.exit("找不到 DSH_BIN 或 Node，请先执行 bash scripts/setup_env.sh")
PY
  docker image inspect anthill-bash-worker >/dev/null || {
    echo "请启动 Docker 并确保已通过 scripts/setup_env.sh 构建 anthill-bash-worker" >&2
    return 1
  }

  SESSION_DIR="${SESSION_DIR:-$runs_dir/session-$(date +%Y%m%d-%H%M%S)}"
  mkdir -p "$SESSION_DIR" || return 1
  SESSION_DIR="$(cd "$SESSION_DIR" && pwd)" || return 1
  SESSION_LOG="$SESSION_DIR/session.log"
  CSV_FILE="$SESSION_DIR/results.csv"

  "$PY" - "$CSV_FILE" <<'PY' || return 1
import csv
import sys
from pathlib import Path

HEADER = ["题目编号", "诊断结果", "开始时间", "结束时间", "case_id", "agent_trajectory"]
path = Path(sys.argv[1])
if not path.is_file() or path.stat().st_size == 0:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerow(HEADER)
else:
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        rows, changed = [HEADER], True
    elif rows[0] == HEADER:
        changed = False
    elif rows[0] == HEADER[:4]:
        # 旧版 4 列 CSV 自动补齐 case_id / agent_trajectory 两列
        rows[0] = HEADER
        rows[1:] = [
            row + [""] * (len(HEADER) - len(row)) if len(row) < len(HEADER) else row
            for row in rows[1:]
        ]
        changed = True
    else:
        raise SystemExit("results.csv 表头无法识别，已停止以免写入错列")
    if changed:
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows(rows)
PY

  log "会话目录: $SESSION_DIR"
  log "题目列表(${#numbers[@]} 题): ${numbers[*]}"
  log "结果 CSV: $CSV_FILE"
  log "DSH + Workspace（付费），每题保存 SDK 记录，服务模式: $mode"
  if [[ "$QUESTION_TIMEOUT" != 0 ]]; then
    log "每题超时: ${QUESTION_TIMEOUT}s"
  fi

  local total=${#numbers[@]} idx=0 n status rc duration
  local start_time end_time start_epoch stamp run_name run_dir qlog
  local completed=0 noresult=0
  local summary
  local -a cmd

  for n in "${numbers[@]}"; do
    idx=$((idx + 1))
    stamp="$(date +%Y%m%d-%H%M%S)"
    run_name="${stamp}-Q${n}"
    run_dir="$SESSION_DIR/$run_name"
    qlog="$SESSION_DIR/${run_name}.log"
    start_time="$(date '+%Y-%m-%d %H:%M:%S')"
    start_epoch="$(date +%s)"

    log "[$idx/$total] 开始 第 $n 题 -> $run_dir"

    # 单题独立视图，避免并行批次清理彼此的回显。
    ANTHILL_PUBLIC_VIEW="$(mktemp -d "$SESSION_DIR/.view-XXXXXX")" || return 1
    export ANTHILL_PUBLIC_VIEW
    cmd=("$PY" -u scripts/run_public_revision.py --question "$n" --run-dir "$run_dir")
    if [[ "$mode" != external ]]; then
      cmd+=(--serve)
    fi
    if [[ -n "${SERVER:-}" ]]; then
      cmd+=(--server "$SERVER")
    fi
    run_question "${cmd[@]}" 2>&1 | tee "$qlog"
    status=${PIPESTATUS[0]}
    end_time="$(date '+%Y-%m-%d %H:%M:%S')"
    duration=$(($(date +%s) - start_epoch))

    summary=""
    rc=0
    summary="$(record_result "$CSV_FILE" "$n" "$run_dir" "$status" "$start_time" "$end_time")" || rc=$?
    if ((rc == 0)); then
      completed=$((completed + 1))
    else
      noresult=$((noresult + 1))
    fi
    [[ -n "$summary" ]] || summary="结果提取失败（见上方输出）"

    rm -rf -- "$ANTHILL_PUBLIC_VIEW"
    if ((status == 130)); then return 130; fi

    log "[$idx/$total] 结束 第 $n 题: exit=$status 用时=${duration}s $summary"
  done

  log "全部结束: 共 $total 题，已写入诊断结果 $completed 题，无诊断结果 $noresult 题"
  log "结果 CSV: $CSV_FILE"
  log "会话目录: $SESSION_DIR"
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
