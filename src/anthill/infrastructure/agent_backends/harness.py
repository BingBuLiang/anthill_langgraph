"""Official SDK runtime with a loopback-only simulated Messages provider."""

import asyncio
import json
import secrets
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.agent_backends.messages_mock import completion

HERE = Path(__file__).resolve().parent


class HarnessBackend:
    runtime_id = "dsh-mock"
    token_bound = 1_000_000

    def __init__(self, binary, provider, archive=None):
        if not binary:
            raise ValueError("Set DSH_BIN to the installed 0.4.0-rc.2 dsh executable")
        self.binary = Path(binary).resolve(strict=True)
        manifest = json.loads((self.binary.parents[1] / "package.json").read_text())
        if (manifest["name"], manifest["version"]) != ("@deepseek-ai/dsh", "0.4.0-rc.2"):
            raise ValueError("Expected @deepseek-ai/dsh 0.4.0-rc.2")
        self.provider = provider
        if archive is not None:
            archive.touch(mode=0o600, exist_ok=False)
        self.archive = archive
        self.sequence = 0

    async def invoke_proposal(self, role, instructions, context, schema, *, max_tokens):
        # Intake is an empty, conservative mock proposal. Host freezes the task.
        return schema.model_validate({}), 0

    def log(self, actor, kind, data):
        if self.archive:
            with self.archive.open("a") as out:
                print(
                    json.dumps(dict(actor=actor, kind=kind, data=data), ensure_ascii=False),
                    file=out,
                )

    async def run_session(self, tools, prompt, charge):
        from deepseek_harness import DeepSeekHarness

        actor = tools.actor
        role = tools.roles.get(tools.role)
        loop = asyncio.get_running_loop()
        key = "/" + secrets.token_hex(32)
        self.idle_request = None
        pending = None
        failure = None
        running = set()

        async def handle(path, wire):
            nonlocal pending
            if failure:
                raise failure
            body = json.loads(wire)
            if path == key:
                if not pending or pending[:2] != (body.get("name"), body.get("args")):
                    raise ContractViolation("UNEXPECTED_TOOL_CALLBACK")
                if len(pending) == 4 and pending[3] != body["call_id"]:
                    raise ContractViolation("UNEXPECTED_TOOL_ID")
                prior = pending[2]
                pending = None
                output = await tools.invoke(**body, wire=prior)
                if self.runtime_id == "dsh":
                    self.log(actor, "tool", dict(**body, result=output))
                return "application/json", json.dumps(output, ensure_ascii=False)
            if path != key + "/v1/messages" or pending:
                raise ContractViolation("UNEXPECTED_MODEL_REQUEST")
            if any(k.startswith("dsh_") for k in body):
                raise ContractViolation("UNEXPECTED_TELEMETRY")
            compact = "CONTEXT CHECKPOINT COMPACTION" in str(body["messages"][-1])
            if not compact and (
                {t["name"] for t in body["tools"]} != tools.menu.keys()
                or role.instructions.strip() not in body["system"]
            ):
                raise ContractViolation("SDK_MENU_OR_PROMPT_CHANGED")
            tokens = (len(wire) + 2) // 3
            if tokens + body["max_tokens"] > self.token_bound:
                raise ContractViolation("DSH_REQUEST_TOO_LARGE")
            if self.runtime_id == "dsh":
                if tools.yielded:
                    self.log(actor, "host_yield", {})
                    return "text/event-stream", "".join(completion(self.sequence, "Yield", 0))
                data, action = await self.forward(actor, body, compact, charge)
                if action:
                    name, args, call_id = action
                    if name not in tools.menu:
                        raise ContractViolation("UNAVAILABLE_TOOL")
                    pending = (name, args, wire, call_id)
                elif not compact and tools.initial:
                    self.idle_request = wire
                return "text/event-stream", data
            charge(actor, tokens, body["max_tokens"], compact)
            self.sequence += 1
            self.log(actor, "request", body)
            action = (
                "Mock checkpoint. Recheck original evidence."
                if compact
                else self.provider(tools.role, body)
            )
            if not isinstance(action, str):
                name, args = action
                if name not in tools.menu:
                    raise ContractViolation("UNAVAILABLE_TOOL")
                pending = (name, args, wire)
            elif not compact and tools.initial and not tools.yielded:
                self.idle_request = wire
            data = "".join(completion(self.sequence, action, tokens))
            self.log(actor, "response", data)
            return "text/event-stream", data

        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, *args):
                pass

            def do_POST(self):
                nonlocal failure
                if self.path not in (key, key + "/v1/messages"):
                    self.send_error(404)
                    return
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 2_000_000:
                    self.send_error(413)
                    return
                future = asyncio.run_coroutine_threadsafe(
                    handle(self.path, self.rfile.read(size)), loop
                )
                running.add(future)
                try:
                    mime, data = future.result(135)
                except Exception as exc:
                    failure = exc
                    self.send_error(403)
                    return
                finally:
                    running.discard(future)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                if tools.handoff and mime == "application/json":
                    self.send_header("Anthill-Handoff", "required")
                self.end_headers()
                self.wfile.write(data.encode())

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            endpoint = f"http://127.0.0.1:{server.server_port}{key}"
            home = getattr(self, "session_dir", self.root) / actor
            resume = home.exists()
            home.mkdir(parents=True, exist_ok=True)
            sdk = DeepSeekHarness(
                dsh_bin=str(self.launcher),
                profile="sdk-minimal",
                cwd=str(home),
                dsh_home=str(home / "home"),
                patches=(str(self.root / "patch.yml"),),
                base_url=endpoint + "/v1",
                api_key="offline-only",
                max_tokens=6000,
                request_timeout_seconds=130 if self.runtime_id == "dsh" else 20,
                env=dict(
                    HOME=str(home),
                    ANTHILL_MENU=json.dumps(list(tools.menu.values())),
                    ANTHILL_CALLBACK=endpoint,
                    DSH_SYSTEM_PROMPT=role.instructions,
                ),
            )
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
            try:
                if resume:
                    await asyncio.to_thread(sdk.resume_session, actor)
                result = await asyncio.to_thread(
                    sdk.run,
                    prompt,
                    session_id=actor,
                    on_notification=lambda n: self.log(actor, "notification", asdict(n)),
                )
                if failure:
                    raise failure
                if pending or result.finish_reason == "error":
                    raise ContractViolation("SDK_SESSION_FAILED")
                return result
            finally:
                for future in tuple(running):
                    future.cancel()
                await asyncio.to_thread(sdk.close)
                await asyncio.to_thread(server.shutdown)

    def __enter__(self):
        import shlex

        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "patch.yml").write_text(
            (HERE / "isolated.yml")
            .read_text()
            .replace("PLUGIN_PATH", json.dumps(str(HERE / "bridge.mjs")))
        )
        # SDK inherits the entire Python environment. Only forward these values to Node.
        self.launcher = self.root / "launch"
        keys = (
            "HOME PATH DSH_HOME DSH_SYSTEM_PROMPT DEEPSEEK_BASE_URL "
            "DEEPSEEK_API_KEY ANTHILL_MENU ANTHILL_CALLBACK"
        )
        args = " ".join(f'{k}="${k}"' for k in keys.split())
        self.launcher.write_text(
            f'#!/bin/sh\nexec /usr/bin/env -i {args} {shlex.quote(str(self.binary))} "$@"\n'
        )
        self.launcher.chmod(0o700)
        return self

    def __exit__(self, *args):
        self.temp.cleanup()
