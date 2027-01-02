"""Build a local, script-free SDK index. Raw network data stays in the run directory."""

import json
import sys
from html import escape
from pathlib import Path


def export(directory):
    calls = {}
    usage = {}
    with (directory / "dsh.jsonl").open() as stream:
        for line in stream:
            row = json.loads(line)
            d = row["data"]
            if row["kind"] == "tool":
                calls[d["call_id"]] = d
            if row["kind"] == "usage":
                usage[d["index"]] = d

    def pretty(value):
        return escape(json.dumps(value, ensure_ascii=False, indent=2))

    question = directory / "public_question.json"
    label = "Q81"
    if question.exists():
        label = "Q" + str(int(json.loads(question.read_text())["question_number"]))
    parts = [
        """<!doctype html><meta charset="utf-8"><title>Anthill · __CASE__</title>
    <style>body{max-width:1050px;margin:42px auto;background:#f3f6fa;color:#17344a;font:16px system-ui}
    details{background:white;padding:15px;margin:6px;border-radius:8px}summary{cursor:pointer}
    pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px;max-height:65vh;overflow:auto}
    a{color:#12627a} small{float:right;color:#526981}h1{font-size:28px}</style>
    <h1>__CASE__　·　DeepSeek Flash　/　SDK 请求轨迹</h1>""".replace("__CASE__", label)
    ]
    parts.append(
        f"<p>{len(usage)} 次已计量请求　输入 {sum(u['input'] for u in usage.values()):,}　"
        f"输出 {sum(u['output'] for u in usage.values()):,} tokens</p>"
    )
    report = directory / (directory.name + ".json")
    last_action = None
    if report.exists():
        result = json.loads(report.read_text())
        reason = result["termination"].get("reason_code", "")
        parts.append(f"<p>{escape(result['status'])}　{escape(reason or '')}</p>")
        actions = [e for e in result["diagnosis_trace"] if e["kind"] == "action"]
        if reason == "EXECUTION_LOOP_STALLED" and len(actions) == len(calls) + 1:
            last_action = actions[-1]
    for target in ("workspace/", "sessions/", "trace_replay.html", report.name, "dsh.jsonl"):
        if (directory / target).exists():
            parts.append(f'<a href="{target}">{target}</a>　')
    for req in sorted((directory / "sdk").glob("*.request.json")):
        stem = req.name.split(".")[0]
        response = req.with_name(stem + ".response.sse")
        stats = usage.get(int(stem.split("-")[0]), {})
        texts, ids, fragments = [], {}, {}
        messages = req.with_name(stem + ".messages.sse")
        if not messages.exists():
            messages = response
        if messages.exists():
            for line in messages.read_text().splitlines():
                if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                    continue
                e = json.loads(line[5:])
                if e.get("content_block", {}).get("type") == "tool_use":
                    ids[e["index"]] = e["content_block"]["id"]
                if "partial_json" in e.get("delta", {}):
                    fragments.setdefault(e["index"], []).append(e["delta"]["partial_json"])
                if "text" in e.get("delta", {}):
                    texts.append(e["delta"]["text"])
        title = ", ".join(stats.get("tools", [])) or (
            "压缩" if stats.get("compact") else "文本或未完成"
        )
        parts.append(
            f"<details><summary><small>输入 {stats.get('input', '—')}　输出 {stats.get('output', '—')}　"
            f"{stats.get('seconds', '—')} s</small>{escape(stem)}　{escape(title)}</summary>"
            f'<p><a href="sdk/{escape(req.name)}">请求 JSON</a>　'
            f'<a href="sdk/{escape(response.name)}">原始响应 SSE</a></p>'
            f"<pre>{escape(''.join(texts))}</pre>"
        )
        for index, cid in ids.items():
            tool = calls.get(cid, {})
            if not tool and last_action and stats.get("index") == max(usage):
                parts.append("<p>Host 停止调查，本次执行结果未送回模型。</p>")
                tool = dict(
                    args=json.loads("".join(fragments.get(index, [])) or "{}"),
                    result=last_action["feedback"],
                )
            result = tool.get("result", {})
            args = tool.get("args") or {}
            if args.get("command"):
                device = f" · {escape(str(args['device']))}" if args.get("device") else ""
                parts.append(
                    f"<b>调查目的</b><pre>{escape(str(args.get('purpose') or '未记录'))}</pre>"
                    f"<b>命令{device}</b><pre>{escape(str(args['command']))}</pre>"
                )
                if isinstance(result, dict) and "output" in result:
                    parts.append(f"<b>执行结果</b><pre>{escape(result['output'])}</pre>")
                    result = {k: v for k, v in result.items() if k != "output"}
                    parts.append(f"<b>执行状态</b><pre>{pretty(result)}</pre>")
                else:
                    parts.append(f"<b>执行结果</b><pre>{pretty(result)}</pre>")
                continue
            parts.append(
                f"<b>工具参数</b><pre>{pretty(tool.get('args'))}</pre>"
                f"<b>工具返回</b><pre>{pretty(result)}</pre>"
            )
        parts.append("</details>")
    (directory / "index.html").write_text("\n".join(parts))


if __name__ == "__main__":
    export(Path(sys.argv[1]))
