"""Official SDK runtime with a loopback-only simulated Messages provider."""

import asyncio
import json
import logging
import secrets
import threading
from concurrent.futures import wait
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ValidationError

from anthill.agents.models import InvalidProposal
from anthill.contracts.errors import ContractViolation, PermissionDenied, ToolCallbackTimeout
from anthill.infrastructure.agent_backends.messages_mock import completion

HERE = Path(__file__).resolve().parent


def tool_batch(data, menu, *, forced_handoff=False, decode=json.loads):
    """Bind ordered SDK callbacks to the complete provider response before any writes."""
    return _parse_batch(data, menu, forced_handoff, decode)[0]


def _closing_suffix(raw):
    """Only called after the JSON parser has accepted the prefix up to EOF."""
    stack = []
    quoted = escaped = False
    for char in raw:
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted:
            if char in "{[":
                stack.append("}" if char == "{" else "]")
            elif char in "}]" and (not stack or stack.pop() != char):
                return ""
    return "" if quoted else "".join(reversed(stack))


def _parse_batch(data, menu, forced_handoff, decode, *, recover=False):
    blocks = {}
    fragments = {}
    last_delta = {}
    stop = None
    finished = False
    for number, line in enumerate(data.splitlines()):
        if not line.startswith("data:"):
            continue
        event = decode(line[5:])
        kind = event["type"]
        if kind == "content_block_start" and event["content_block"]["type"] == "tool_use":
            index = event["index"]
            if index in blocks:
                raise ContractViolation("DUPLICATE_TOOL_INDEX")
            blocks[index] = event["content_block"]
            fragments[index] = []
        elif kind == "content_block_delta" and event["delta"]["type"] == "input_json_delta":
            fragments[event["index"]].append(event["delta"]["partial_json"])
            last_delta[event["index"]] = number
        elif kind == "message_delta":
            stop = event["delta"]["stop_reason"]
        elif kind == "message_stop":
            finished = True
    if not finished or bool(blocks) != (stop == "tool_use"):
        raise ContractViolation("INCOMPLETE_MODEL_RESPONSE")
    errors = {}
    repairs = {}
    calls = []
    ids = set()
    for index, block in blocks.items():
        name, uid = block["name"], block["id"]
        if name not in menu and not (forced_handoff and set(menu) == {"handoff"}):
            raise ContractViolation("UNAVAILABLE_TOOL")
        if not isinstance(uid, str) or not uid or uid in ids:
            raise ContractViolation("INVALID_TOOL_ID")
        ids.add(uid)
        raw = "".join(fragments[index])
        try:
            args = decode(raw) if fragments[index] else block["input"]
        except json.JSONDecodeError as exc:
            suffix = _closing_suffix(raw) if exc.pos == len(raw) else ""
            args = None
            if suffix:
                try:
                    args = decode(raw + suffix)
                except json.JSONDecodeError:
                    pass
            if not isinstance(args, dict):
                if not recover:
                    raise
                errors[index] = f"{name} ({uid}): {exc}"
                args = {}
            else:
                repairs[index] = (last_delta[index], suffix)
        if not isinstance(args, dict):
            if not recover:
                raise ContractViolation("INVALID_TOOL_ARGUMENTS")
            errors[index] = f"{name} ({uid}): expected a JSON object"
            args = {}
        calls.append((name, args, uid))
    return calls, errors, repairs


def _argument_stream(data, errors, repairs):
    # DSH rejects malformed JSON before callbacks. Preserve IDs and usage, replacing
    # only invalid inputs with inert objects for the feedback-only callbacks.
    sent = set()
    for number, line in enumerate(data.splitlines(keepends=True)):
        if line.startswith("data:"):
            event = json.loads(line[5:])
            index = event.get("index")
            if index in repairs and repairs[index][0] == number:
                event["delta"]["partial_json"] += repairs[index][1]
                line = "data: " + json.dumps(event) + "\n"
            elif index in errors:
                if event["type"] == "content_block_start":
                    event["content_block"]["input"] = {}
                elif event["type"] == "content_block_delta":
                    event["delta"]["partial_json"] = "" if index in sent else "{}"
                    sent.add(index)
                line = "data: " + json.dumps(event) + "\n"
        yield line


class HarnessBackend:
    runtime_id = "dsh-mock"
    model_id = "deepseek-flash"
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

    async def invoke_interpretation[T: BaseModel](
        self, instructions: str, question: str, schema: type[T], *, max_tokens: int,
        feedback: str | None = None,
    ) -> tuple[T | None, int]:
        try:
            return schema.model_validate(self.provider.interpret(question)), 0
        except ValidationError as exc:
            raise InvalidProposal("Invalid interpret_task response", 0) from exc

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
        pending: tuple[list, bytes, int, dict | None] | None = None
        failure = None
        running = set()
        closing = False
        callback = None
        timed_out = None

        def cancel_callback():
            if callback is not None and not callback.done() and not callback.cancelling():
                callback.cancel()

        async def handle(path, wire):
            nonlocal pending, callback
            if closing:
                raise asyncio.CancelledError
            if failure:
                raise failure
            body = json.loads(wire)
            if path == key:
                if not pending:
                    raise ContractViolation("UNEXPECTED_TOOL_CALLBACK")
                calls, prior, ordinal, rejection = pending
                name, args, uid = calls[ordinal]
                expected = dict(name=name, args=args, call_id=uid)
                if json.dumps(body, sort_keys=True) != json.dumps(expected, sort_keys=True):
                    raise ContractViolation("UNEXPECTED_TOOL_CALLBACK")
                output = rejection
                if output is None:
                    # The serial HTTP server admits one tool at a time. A cancelled
                    # cross-thread Future does not prove the asyncio task has exited.
                    callback = asyncio.current_task()
                    if failure:
                        raise failure
                    output = await tools.invoke(calls, ordinal, prior)
                pending = None
                if ordinal + 1 < len(calls):
                    pending = (calls, prior, ordinal + 1, rejection)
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
            body.update(model=self.model_id, thinking={"type": "disabled"})
            body.pop("output_config", None)
            wire = json.dumps(body, ensure_ascii=False).encode()
            tokens = (len(wire) + 2) // 3
            if tokens + body["max_tokens"] > self.token_bound:
                raise ContractViolation("DSH_REQUEST_TOO_LARGE")
            if self.runtime_id == "dsh":
                if tools.yielded:
                    self.log(actor, "host_yield", {})
                    return "text/event-stream", "".join(completion(self.sequence, "Yield", 0))
                data = await self.forward(actor, body, compact, charge)
            else:
                charge(actor, tokens, body["max_tokens"], compact)
                self.sequence += 1
                self.log(actor, "request", body)
                action = (
                    "Mock checkpoint. Recheck original evidence."
                    if compact
                    else self.provider(tools.role, body)
                )
                data = "".join(completion(self.sequence, action, tokens))
                self.log(actor, "response", data)
            calls, errors, repairs = _parse_batch(
                data,
                {} if compact or tools.yielded else tools.menu,
                forced_handoff=bool(tools.handoff and not compact and not tools.yielded),
                decode=json.loads,
                recover=True,
            )
            if calls:
                rejection = None
                if repairs or errors:
                    data = "".join(_argument_stream(data, errors, repairs))
                if repairs:
                    suffixes = {i: suffix for i, (_, suffix) in repairs.items()}
                    self.log(
                        actor, "tool_argument_repair", dict(index=self.sequence, suffixes=suffixes)
                    )
                if errors:
                    rejection = dict(
                        **tools.reject_arguments([uid for _, _, uid in calls]),
                        status="REJECTED",
                        reason_code="INVALID_TOOL_ARGUMENTS",
                        errors=list(errors.values()),
                        guidance=(
                            "No calls executed. Please regenerate the entire batch "
                            "with complete JSON objects as tool arguments."
                        ),
                    )
                pending = (calls, wire, 0, rejection)
            elif not compact and tools.initial and not tools.yielded:
                self.idle_request = wire
            return "text/event-stream", data

        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, *args):
                pass

            def do_POST(self):
                nonlocal failure, timed_out
                if self.path not in (key, key + "/v1/messages"):
                    self.send_error(404)
                    return
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 2_000_000:
                    self.send_error(413)
                    return
                batch = pending if self.path == key else None
                future = asyncio.run_coroutine_threadsafe(
                    handle(self.path, self.rfile.read(size)), loop
                )
                if self.path != key:
                    running.add(future)
                try:
                    # A completed callback can itself raise TimeoutError.
                    done, _ = wait((future,), timeout=135)
                    if not done:
                        if self.path == key:
                            raise ToolCallbackTimeout()
                        raise TimeoutError()
                    mime, data = future.result()
                except Exception as exc:
                    if failure is None:
                        failure = exc
                        if isinstance(exc, ToolCallbackTimeout):
                            timed_out = batch
                            loop.call_soon_threadsafe(cancel_callback)
                    upstream = getattr(getattr(failure, "response", None), "status_code", None)
                    if isinstance(failure, TimeoutError):
                        self.send_error(504)
                    elif isinstance(failure, PermissionDenied):
                        self.send_error(403)
                    else:
                        self.send_error(upstream if upstream in (401, 403) else 500)
                    return
                finally:
                    running.discard(future)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                if tools.reminder and mime == "application/json":
                    self.send_header("Anthill-Notice", tools.reminder)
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

            async def close_session():
                if callback is not None:
                    await asyncio.wait((callback,))
                try:
                    await asyncio.to_thread(sdk.close)
                finally:
                    await asyncio.to_thread(server.shutdown)
                if timed_out is None:
                    return
                if callback and not callback.cancelled() and (error := callback.exception()):
                    logging.error("Tool failed after callback timeout", exc_info=error)
                if self.archive:
                    calls, _, ordinal, _ = timed_out
                    name, _, uid = calls[ordinal]
                    try:
                        self.log(actor, "tool_callback_timeout", dict(
                            name=name, call_id=uid, ordinal=ordinal,
                            **tools.callback_status(calls, ordinal),
                        ))
                    except Exception:
                        logging.exception("Could not audit tool callback timeout for %s", actor)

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
            except Exception as exc:
                # SDK retries may end in a secondary error instead of a RunResult.
                if isinstance(failure, TimeoutError) and exc is not failure:
                    raise failure from exc
                raise
            finally:
                closing = True
                for future in tuple(running):
                    future.cancel()
                cancel_callback()
                # Never let a second cancellation interrupt external settlement.
                cleanup = asyncio.create_task(close_session())
                cancelled = None
                while not cleanup.done():
                    try:
                        await asyncio.wait((cleanup,))
                    except asyncio.CancelledError as exc:
                        cancelled = exc
                cleanup.result()
                if cancelled:
                    raise cancelled

    def __enter__(self):
        import shlex

        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "patch.yml").write_text(
            (HERE / "isolated.yml")
            .read_text()
            .replace("REMINDER_PATH", json.dumps(str(HERE / "repeat.mjs")))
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
