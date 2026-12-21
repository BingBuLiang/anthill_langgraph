"""Offline fakes for GNS3 controller HTTP and node console tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from anthill.evidence.raw_outputs import RawOutputError

IAC, DONT, DO, WONT, WILL = 255, 254, 253, 252, 251
NEGOTIATION = bytes([IAC, WILL, 1, IAC, WILL, 3, IAC, WILL, 0, IAC, DO, 0])


class FakeGns3Server:
    """Real local HTTP server that mimics the read-only GNS3 v3 endpoints."""

    def __init__(self, *, username: str = "admin", password: str = "secret") -> None:
        self.username = username
        self.password = password
        self.projects: list[dict] = []
        self.nodes: dict[str, list[dict]] = {}
        self.links: dict[str, list[dict]] = {}
        self.templates: list[dict] = []
        self.tokens: set[str] = set()
        self.auth_calls = 0
        self.requests: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str, dict]] = []
        self.console_ports: dict[str, int] = {}
        self.redirect_paths: set[str] = set()
        self.oversized_paths: set[str] = set()
        self.oversized_body = b"x" * 8192
        self._lock = threading.Lock()
        self._token_count = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> FakeGns3Server:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:  # silence test output
                pass

            def _send(self, status: int, body: bytes, *, headers: dict | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def _token_ok(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else None
                with fake._lock:
                    return token in fake.tokens

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                with fake._lock:
                    fake.requests.append(("POST", self.path))
                if self.path == "/v3/access/users/authenticate":
                    with fake._lock:
                        fake.auth_calls += 1
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        data = {}
                    if (
                        isinstance(data, dict)
                        and data.get("username") == fake.username
                        and data.get("password") == fake.password
                    ):
                        with fake._lock:
                            fake._token_count += 1
                            token = f"fake-token-{fake._token_count}"
                            fake.tokens.add(token)
                        self._send(
                            200,
                            json.dumps({"access_token": token, "token_type": "bearer"}).encode(),
                        )
                    else:
                        self._send(401, b'{"message":"Invalid credentials"}')
                    return
                if not self._token_ok():
                    self._send(401, b'{"message":"Unauthorized"}')
                    return
                try:
                    data = json.loads(raw) if raw else {}
                except ValueError:
                    data = {}
                status, payload = fake.handle_write(
                    "POST", self.path, data if isinstance(data, dict) else {},
                )
                self._send(status, b"" if payload is None else json.dumps(payload).encode())

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                with fake._lock:
                    fake.requests.append(("PUT", self.path))
                if not self._token_ok():
                    self._send(401, b'{"message":"Unauthorized"}')
                    return
                try:
                    data = json.loads(raw) if raw else {}
                except ValueError:
                    data = {}
                status, payload = fake.handle_write(
                    "PUT", self.path, data if isinstance(data, dict) else {},
                )
                self._send(status, b"" if payload is None else json.dumps(payload).encode())

            def do_GET(self) -> None:
                with fake._lock:
                    fake.requests.append(("GET", self.path))
                auth = self.headers.get("Authorization") or ""
                token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else None
                with fake._lock:
                    authorized = token in fake.tokens
                if not authorized:
                    self._send(401, b'{"message":"Unauthorized"}')
                    return
                if self.path in fake.redirect_paths:
                    self.send_response(302)
                    self.send_header("Location", "/v3/version")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path in fake.oversized_paths:
                    self._send(200, fake.oversized_body)
                    return
                payload = fake.route(self.path)
                if payload is None:
                    self._send(404, b'{"message":"Not found"}')
                    return
                self._send(200, json.dumps(payload).encode())

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=5)
            self._server = None
            self._thread = None

    def __enter__(self) -> FakeGns3Server:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def expire_tokens(self) -> None:
        with self._lock:
            self.tokens.clear()

    def route(self, path: str) -> object | None:
        if path == "/v3/version":
            return {"version": "3.0.6"}
        if path == "/v3/projects":
            return self.projects
        if path == "/v3/templates":
            return self.templates
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "v3" and parts[2] == "projects":
            for project in self.projects:
                if project.get("project_id") == parts[3]:
                    return project
            return None
        if (
            len(parts) == 6
            and parts[1] == "v3"
            and parts[2] == "projects"
            and parts[4] == "nodes"
        ):
            for node in self.nodes.get(parts[3], []):
                if node.get("node_id") == parts[5]:
                    return node
            return None
        if (
            len(parts) == 5
            and parts[1] == "v3"
            and parts[2] == "projects"
            and parts[4] in {"nodes", "links"}
            and any(project.get("project_id") == parts[3] for project in self.projects)
        ):
            store = self.nodes if parts[4] == "nodes" else self.links
            return store.get(parts[3], [])
        return None

    def handle_write(self, method: str, path: str, data: dict) -> tuple[int, object | None]:
        """Apply provisioning writes to in-memory state; return (status, payload)."""
        with self._lock:
            self.writes.append((method, path, data))
            parts = path.split("/")
            if method == "POST" and path == "/v3/projects":
                name = data.get("name")
                if not isinstance(name, str) or not name:
                    return 400, {"message": "name is required"}
                if any(project.get("name") == name for project in self.projects):
                    return 409, {"message": f"Project {name} already exists"}
                project_id = str(uuid.uuid4())
                project = {"name": name, "project_id": project_id, "status": "opened"}
                self.projects.append(project)
                self.nodes.setdefault(project_id, [])
                self.links.setdefault(project_id, [])
                return 201, project
            if (
                method == "POST"
                and len(parts) == 5
                and parts[1] == "v3"
                and parts[2] == "projects"
                and parts[4] == "nodes"
            ):
                project_id = parts[3]
                if not any(p.get("project_id") == project_id for p in self.projects):
                    return 404, {"message": "Project not found"}
                name = data.get("name")
                node_type = data.get("node_type")
                if not isinstance(name, str) or not isinstance(node_type, str):
                    return 400, {"message": "name and node_type are required"}
                nodes = self.nodes.setdefault(project_id, [])
                index = len(nodes)
                node_id = str(uuid.uuid4())
                if node_type == "vpcs":
                    node = {
                        "node_id": node_id, "name": name, "node_type": "vpcs",
                        "status": "stopped",
                        "console": self.console_ports.get(name, 5001 + index),
                        "console_host": "127.0.0.1", "console_type": "telnet",
                        "template_id": "tpl-vpcs",
                        "ports": [{"name": "Ethernet0", "adapter_number": 0, "port_number": 0}],
                    }
                else:
                    mapping = (data.get("properties") or {}).get("ports_mapping") or []
                    ports = [
                        {
                            "name": str(item.get("name")),
                            "adapter_number": 0,
                            "port_number": int(item.get("port_number", 0)),
                            "type": "access",
                            "vlan": 1,
                        }
                        for item in mapping
                        if isinstance(item, dict)
                    ]
                    node = {
                        "node_id": node_id, "name": name, "node_type": node_type,
                        "status": "started",
                        "console": 5001 + index, "console_host": "127.0.0.1",
                        "console_type": "none", "template_id": "tpl-switch",
                        "ports": ports or [
                            {"name": "Ethernet0", "adapter_number": 0, "port_number": 0}
                        ],
                    }
                nodes.append(node)
                return 201, node
            if (
                method == "POST"
                and len(parts) == 7
                and parts[1] == "v3"
                and parts[2] == "projects"
                and parts[4] == "nodes"
                and parts[6] == "start"
            ):
                project_id, node_id = parts[3], parts[5]
                for node in self.nodes.get(project_id, []):
                    if node.get("node_id") == node_id:
                        node["status"] = "started"
                        return 204, None
                return 404, {"message": "Node not found"}
            if (
                method == "POST"
                and len(parts) == 5
                and parts[1] == "v3"
                and parts[2] == "projects"
                and parts[4] == "links"
            ):
                project_id = parts[3]
                if not any(p.get("project_id") == project_id for p in self.projects):
                    return 404, {"message": "Project not found"}
                link = {"link_id": str(uuid.uuid4()), "nodes": data.get("nodes") or []}
                self.links.setdefault(project_id, []).append(link)
                return 201, link
            if (
                method == "PUT"
                and len(parts) == 6
                and parts[1] == "v3"
                and parts[2] == "projects"
                and parts[4] == "nodes"
            ):
                project_id, node_id = parts[3], parts[5]
                for node in self.nodes.get(project_id, []):
                    if node.get("node_id") == node_id:
                        for key in ("name", "x", "y", "properties"):
                            if key in data:
                                node[key] = data[key]
                        return 200, node
                return 404, {"message": "Node not found"}
            return 404, {"message": "Not found"}

    def add_project(
        self, name: str, project_id: str, *, status: str = "opened",
    ) -> dict:
        project = {"name": name, "project_id": project_id, "status": status}
        self.projects.append(project)
        self.nodes.setdefault(project_id, [])
        self.links.setdefault(project_id, [])
        return project

    def add_node(self, project_id: str, node_id: str, name: str, **fields) -> dict:
        node = {
            "node_id": node_id,
            "name": name,
            "node_type": "vpcs",
            "status": "started",
            "console": 5001,
            "console_host": "0.0.0.0",
            "console_type": "telnet",
            "template_id": "tpl-vpcs",
        }
        node.update(fields)
        self.nodes.setdefault(project_id, []).append(node)
        return node


class FakeConsole:
    """Telnet-style VPCS console fake with explicit transport failure modes."""

    def __init__(
        self,
        name: str = "PC1",
        outputs: dict[str, str] | None = None,
        *,
        mode: str = "normal",
        greeting: bytes | None = None,
    ) -> None:
        self.name = name
        self.outputs = dict(outputs or {})
        self.mode = mode
        self.greeting = greeting
        self.connections = 0
        self.commands: list[str] = []
        self.negotiation_replies = b""
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task] = set()
        self.port = 0

    async def start(self) -> FakeConsole:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            for task in list(self._tasks):
                task.cancel()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self.connections += 1
        try:
            if self.mode == "close":
                writer.close()
                await writer.wait_closed()
                return
            if self.mode == "silent":
                await asyncio.sleep(30)
                return
            writer.write(NEGOTIATION if self.greeting is None else self.greeting)
            await writer.drain()
            pending = ""
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                readable = bytearray()
                index = 0
                while index < len(chunk):
                    if (
                        chunk[index] == IAC
                        and index + 2 < len(chunk)
                        and chunk[index + 1] in (WILL, WONT, DO, DONT)
                    ):
                        self.negotiation_replies += chunk[index:index + 3]
                        index += 3
                    elif chunk[index] == IAC and index + 1 < len(chunk) and chunk[index + 1] == IAC:
                        readable.append(IAC)
                        index += 2
                    else:
                        readable.append(chunk[index])
                        index += 1
                text = pending + bytes(readable).decode(errors="replace")
                while "\n" in text:
                    line, text = text.split("\n", 1)
                    line = line.rstrip("\r")
                    if line == "":
                        if self.mode != "no_prompt":
                            writer.write(f"\r\n\r{self.name}> ".encode())
                            await writer.drain()
                        continue
                    await self._reply(line, writer)
                pending = text
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _reply(self, line: str, writer: asyncio.StreamWriter) -> None:
        self.commands.append(line)
        if self.mode in {"silent", "silent_command"}:
            return
        if self.mode == "eof":
            writer.close()
            await writer.wait_closed()
            return
        if self.mode == "flood":
            body = "A" * 100_000
        else:
            body = self.outputs.get(line, f'Bad command: "{line}". Use ? for help.')
        payload = f"{line}\r\n\r\n{body}\r\n\r\n\r{self.name}> ".encode()
        if self.mode == "split":
            for offset in range(0, len(payload), 3):
                writer.write(payload[offset:offset + 3])
                await writer.drain()
                await asyncio.sleep(0)
        else:
            writer.write(payload)
            await writer.drain()


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class MemoryArchive:
    """In-memory RawOutputStore stand-in; the real store relies on POSIX dir_fd calls."""

    def __init__(self, root: Path, case_id: str, *, persistent: bool = True) -> None:
        self.root = root
        self.case_id = case_id
        self.persistent = persistent
        self.blobs: dict[str, bytes] = {}

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        self.blobs[digest] = data
        return digest

    def verify(self, digest: str, size: int) -> None:
        data = self.blobs.get(digest)
        if data is None or len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise RawOutputError("RAW_OUTPUT_DIGEST_MISMATCH")

    def case_directory(self) -> Path:
        path = self.root / "case"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def read_capture(self, digest: str, size: int, *, account=None) -> bytes:
        data = self.blobs.get(digest)
        if data is None or len(data) != size:
            raise RawOutputError("RAW_OUTPUT_MISSING")
        if account is not None:
            account(len(data))
        return data
