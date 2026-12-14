"""Local Qoder CN text relay, not a drop-in OpenAI provider."""
import argparse
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid

MODEL = "DeepSeek-Flash"
MAX_BODY = 8192


def parse_request(data):
    if not isinstance(data, dict) or set(data) - {"model", "messages", "stream"}:
        raise ValueError("unsupported_fields")
    if data.get("model") != MODEL or data.get("stream", False) is not False:
        raise ValueError("only_deepseek_flash_non_streaming_supported")
    messages = data.get("messages")
    if not isinstance(messages, list) or len(messages) != 1:
        raise ValueError("one_user_message_required")
    message = messages[0]
    if not isinstance(message, dict) or set(message) != {"role", "content"} or message["role"] != "user":
        raise ValueError("one_user_message_required")
    prompt = message["content"]
    if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
        raise ValueError("nonempty_text_required")
    return prompt


def qoder_query(cli, prompt):
    env = {k: os.environ[k] for k in ("HOME", "USER") if k in os.environ}
    env["PATH"] = "/usr/bin:/bin:" + str(Path(cli).parent)
    with tempfile.TemporaryDirectory(prefix="qoder-gateway-") as cwd:
        mcp = Path(cwd) / "mcp.json"
        mcp.write_text('{"mcpServers":{}}', encoding="utf-8")
        proc = subprocess.run(
            [cli, "--print", "--model", MODEL, "--output-format", "stream-json",
             "--max-turns", "1", "--max-output-tokens", "256",
             "--max-model-request-retries", "0", "--tools", "",
             "--permission-mode", "dont_ask", "--strict-mcp-config",
             "--mcp-config", str(mcp), "--setting-sources", "",
             "--no-session-persistence", "--", prompt],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=75, check=False,
        )
    if proc.returncode != 0:
        raise ValueError("qoder_cli_failed")
    return parse_reply(proc.stdout)


def parse_reply(stdout):
    assistant = []
    terminal = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant":
            assistant.append(event.get("message"))
        elif event.get("type") == "result":
            terminal = event
    if len(assistant) != 1 or not isinstance(assistant[0], dict) or not terminal:
        raise ValueError("unexpected_qoder_response")
    msg = assistant[0]
    blocks = msg.get("content", [])
    if any(block.get("type") in {"tool_use", "tool_result"} for block in blocks):
        raise ValueError("qoder_tool_output_not_supported")
    reply = "".join(block["text"] for block in blocks if
                    block.get("type") == "text" and isinstance(block.get("text"), str))
    reason = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
              "length": "length"}.get(msg.get("stop_reason"))
    if terminal.get("subtype") != "success" or terminal.get("is_error") or not reply:
        raise ValueError("qoder_completion_not_verified")
    reported = msg.get("model")
    if not isinstance(reported, str) or not re.fullmatch(r"[a-zA-Z0-9_./:-]{1,100}", reported):
        reported = None
    credits = terminal.get("total_credits")
    return reply, reason, {
        "requested_model": MODEL, "reported_model": reported,
        "total_credits": credits if type(credits) in {float, int} else None,
    }


class Gateway(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_):
        pass

    def respond(self, status, payload):
        encoded = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.respond(404, {"error": "not_found"})
        auth = self.headers.get("Authorization", "").encode("utf-8")
        if self.headers.get("Origin") or not hmac.compare_digest(auth, self.server.auth):
            return self.respond(401, {"error": "unauthorized"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                raise ValueError("invalid_body_size")
            try:
                data = json.loads(self.rfile.read(size))
            except (ValueError, TimeoutError) as exc:
                raise ValueError("invalid_json") from exc
            prompt = parse_request(data)
        except ValueError as exc:
            code = str(exc)
            return self.respond(400, {"error": code if re.fullmatch(r"[a-z_]+", code) else "invalid_request"})
        if self.server.remaining == 0:
            return self.respond(429, {"error": "local_request_limit"})
        self.server.remaining -= 1
        try:
            text, finish, metadata = self.server.query(prompt)
        except subprocess.TimeoutExpired:
            return self.respond(504, {"error": "qoder_timeout"})
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            return self.respond(502, {"error": "qoder_failed_without_retry"})
        return self.respond(200, {
            "id": "chatcmpl-qoder-" + uuid.uuid4().hex,
            "object": "chat.completion", "created": int(time.time()),
            "model": metadata["reported_model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": finish}],
            "qoder": metadata,
        })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--live", action="store_true", required=True,
                        help="Explicitly allow one upstream Qoder request that may consume credits")
    options = parser.parse_args()
    cli = shutil.which("qoderclicn") or shutil.which("qodercn")
    if not cli:
        parser.error("Install and sign in to the official Qoder CN CLI first.")
    token = os.environ.get("QODER_GATEWAY_KEY", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{24,256}", token):
        parser.error("Set QODER_GATEWAY_KEY to a random local key, not your Qoder credentials.")
    with HTTPServer(("127.0.0.1", options.port), Gateway) as server:
        server.auth = ("Bearer " + token).encode()
        server.remaining = 1
        server.query = lambda prompt: qoder_query(cli, prompt)
        print(f"Qoder gateway: http://127.0.0.1:{server.server_port}/v1 (one live request)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
