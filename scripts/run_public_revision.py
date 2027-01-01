"""通过 Anthill DSH + Workspace 运行一道 public_revision 公开 RCA 题。

public_revision 存在两套题号，现有流水线并未对齐：

* 题目 JSON 内部记录的是「原始题号」；
* replay server 却按「公开题号」索引回显。

此外 run_ctbench.py 会从 <题目JSON所在目录>/<题号>/ 推导只读命令目录。
本适配脚本在 .anthill/public_run/ 下构造一个“运行视图”让三者对齐，
再委托给未改动的生产入口 scripts/run_ctbench.py。

不修改任何生产代码，也不修改 public_revision 原始数据。

用法（先 source .workspace/activate，真实诊断会调用付费模型）：

  # 一条命令：准备运行视图、启动 replay server、执行诊断
  python scripts/run_public_revision.py --question 1 --serve

  # 或自行启动一次 server，然后运行任意公开题：
  python scripts/run_ctbench_server.py \
      --source public_revision/server_clean_c.py \
      --data-root public_revision/public/devices_outputs/RCA \
      --host 127.0.0.1 --port 8030
  python scripts/run_public_revision.py --question 1

  # 离线链路检查（不调用模型，无需 OPENAI_API_KEY）
  python scripts/run_public_revision.py --question 1 --serve \
      --probe AGG_SW_01 "display interface brief"

  # 只生成运行视图后退出（用于检查题号映射）
  python scripts/run_public_revision.py --question 1 --prepare-only
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(os.environ.get("ANTHILL_BASE") or ROOT).resolve()
if not os.environ.get("ANTHILL_BASE") and not (BASE / "public_revision").exists():
    BASE = ROOT.parent / "anthill_delivery_contract"
PUBLIC = BASE / "public_revision" / "public"
INDEX = PUBLIC / "index.json"
DOTENV = ROOT / ".env" if (ROOT / ".env").is_file() else BASE / ".env"
VIEW = Path(os.environ.get("ANTHILL_PUBLIC_VIEW") or ROOT / ".anthill" / "public_run")
TASK_TYPE = "RCA"  # 本适配脚本仅支持 RCA（题面在 question.text）。


def load_entry(public_number: int) -> dict:
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    matches = [
        q for q in index["questions"]
        if q["task_type"] == TASK_TYPE and q["question_number"] == public_number
    ]
    if len(matches) != 1:
        raise ValueError(
            f"公开 {TASK_TYPE} 第 {public_number} 题：预期 1 条索引记录，实际 {len(matches)} 条"
        )
    return matches[0]


def ensure_capture_view(view_dir: Path, source_dir: Path) -> str:
    """在 .anthill/ 下生成一份自包含的回显视图。

    特意采用普通复制：单题约 2 MB / 910 个文件，且与 junction/symlink 不同，
    之后对视图执行 rm -rf 时绝不会跟随链接删除 public_revision 原始数据。
    """
    if view_dir.exists() or view_dir.is_symlink():
        return "复用"
    view_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_dir, view_dir)
    return "复制"


def prepare_view(public_number: int) -> tuple[Path, dict]:
    entry = load_entry(public_number)
    source_question = PUBLIC / entry["question_json"]
    echo_dir = PUBLIC / entry["echo_directory"]
    if not source_question.is_file() or not echo_dir.is_dir():
        raise FileNotFoundError(
            f"缺少公开题数据：题目={source_question} 回显={echo_dir}"
        )

    raw = json.loads(source_question.read_text(encoding="utf-8"))
    original_number = raw.get("question_number")
    if original_number is None or not str(raw["question"]["text"]).strip():
        raise ValueError(f"公开题目 JSON 无效：{source_question}")

    # 只保留 CTBenchCase.load() 需要的字段；丢弃答案/标签字段，
    # 确保任何标准答案都不会进入运行视图。
    rewritten = {
        "question_number": public_number,
        "scenario_id": raw["scenario_id"],
        "question": {"text": raw["question"]["text"]},
    }
    VIEW.mkdir(parents=True, exist_ok=True)
    question_json = VIEW / f"q{public_number}.json"
    question_json.write_text(
        json.dumps(rewritten, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    kind = ensure_capture_view(VIEW / str(public_number), echo_dir)

    print(f"公开题号     : {public_number}", flush=True)
    print(f"原始题号     : {original_number}", flush=True)
    print(f"题目 JSON    : {question_json}", flush=True)
    print(f"回显目录     : {echo_dir}", flush=True)
    print(f"运行视图目录 : {VIEW / str(public_number)}  [{kind}]", flush=True)
    return question_json, entry


def health_ok(server: str) -> bool:
    url = server.rstrip("/") + "/ip/health"
    try:
        with urllib.request.urlopen(url, timeout=1) as reply:
            return json.loads(reply.read()) == {"status": "ok"}
    except (urllib.error.URLError, ValueError, OSError):
        return False


def start_server(server: str, timeout: int):
    from urllib.parse import urlsplit

    endpoint = urlsplit(server if "://" in server else "http://" + server)
    host = endpoint.hostname or "127.0.0.1"
    port = endpoint.port or 8030
    if health_ok(server):
        raise RuntimeError(f"{server} 已有回放服务，请更换端口或去掉 --serve")
    # 只服务已准备好的运行视图（当前一个或几个题号），而非整个 RCA 数据集：
    # 预加载全部 126030 个回显文件需要数分钟。
    command = [
        sys.executable, str(ROOT / "scripts" / "run_ctbench_server.py"),
        "--source", str(PUBLIC.parent / "server_clean_c.py"),
        "--data-root", str(VIEW),
        "--host", host, "--port", str(port),
    ]
    print(f"正在启动 replay server: {' '.join(command)}", flush=True)
    proc = subprocess.Popen(command, cwd=ROOT)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                "replay server 提前退出；端口可能已被占用。"
                "若已有 server 在运行，请去掉 --serve。"
            )
        if health_ok(server):
            print(f"replay server 已就绪: {server}", flush=True)
            return proc
        time.sleep(0.5)
    proc.terminate()
    raise TimeoutError(f"replay server 在 {timeout}s 内未就绪")


def build_ctbench_argv(question_json: Path, args: argparse.Namespace) -> list[str]:
    argv = [str(question_json), "--question", str(args.question), "--server", args.server,
            "--runtime", "dsh", "--dotenv", str(args.dotenv)]
    if args.run_dir is not None:
        argv += ["--run-dir", str(args.run_dir)]
    if args.probe:
        argv += ["--no-topology-show", "--probe", *args.probe]
    return argv


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--question", type=int, default=1,
                        help="公开 RCA 题号（默认 1）")
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--serve", action="store_true",
                        help="由本进程启动并在结束时停止 replay server")
    parser.add_argument("--serve-timeout", type=int, default=180,
                        help="--serve 健康检查的等待秒数（默认 180）")
    parser.add_argument("--prepare-only", action="store_true",
                        help="仅生成运行视图后退出（不启服务、不调模型）")
    parser.add_argument("--probe", nargs=2, metavar=("DEVICE", "COMMAND"),
                        help="执行离线回显检查，而不是模型诊断")
    parser.add_argument("--dotenv", type=Path, default=os.environ.get("ANTHILL_DOTENV") or DOTENV)
    parser.add_argument("--run-dir", type=Path)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.question < 1:
        parser.error("--question 必须为正整数")

    try:
        question_json, _ = prepare_view(args.question)
        if args.prepare_only:
            return 0

        server_proc = None
        try:
            if args.serve:
                server_proc = start_server(args.server, args.serve_timeout)
            elif not health_ok(args.server):
                raise RuntimeError(
                    f"replay server 在 {args.server} 不健康。"
                    "请用 --serve 启动，或先运行 scripts/run_ctbench_server.py。"
                )

            sys.path.insert(0, str(ROOT / "scripts"))
            sys.path.insert(0, str(ROOT / "src"))
            from run_ctbench import main as ctbench_main  # 需要 anthill 及相关依赖

            return ctbench_main(build_ctbench_argv(question_json, args))
        finally:
            if server_proc is not None and server_proc.poll() is None:
                server_proc.terminate()
                try:
                    server_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server_proc.kill()
    except (ValueError, FileNotFoundError, RuntimeError, TimeoutError) as exc:
        print(f"public_revision 错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
