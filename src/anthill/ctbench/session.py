"""Question-bound API session with immutable files, replay and shared query budgets."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from anthill.ctbench.client import CTBenchClient
from anthill.network_gateway.models import canonical, digest, now, record_ref, strict_json
from anthill.network_gateway.output_files import OUTPUT_SCHEMA, OutputFiles, OutputReader
from anthill.network_gateway.planner import Rejected, valid_request_id


class CTBenchSession:
    def __init__(self, client: CTBenchClient, question_number: int, directory: str | Path, *,
                 max_queries: int = 30, denied_devices=()):
        if type(question_number) is not int or question_number < 1 or type(max_queries) is not int or max_queries < 0:
            raise ValueError("Invalid CTBench question or query budget")
        self.client, self.question_number, self.max_queries = client, question_number, max_queries
        self.denied_devices = frozenset(denied_devices)
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "ctbench.sqlite3"
        self.files = OutputFiles(directory / "outputs")
        identity = canonical({"endpoint": client.endpoint, "question_number": question_number,
                              "max_queries": max_queries, "denied_devices": sorted(self.denied_devices)})
        with closing(self._connect()) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS session (identity BLOB NOT NULL, run_id TEXT NOT NULL, devices BLOB)")
            prior = conn.execute("SELECT identity, run_id FROM session").fetchone()
            if prior and prior[0] != identity:
                raise ValueError("CTBench archive belongs to a different question, server or policy")
            if not prior:
                self.run_id = uuid4().hex
                conn.execute("INSERT INTO session VALUES (?, ?, NULL)", (identity, self.run_id))
                conn.execute("CREATE TABLE query (request_id TEXT PRIMARY KEY, identity BLOB NOT NULL, result BLOB)")
                conn.execute("CREATE TABLE api_audit (id INTEGER PRIMARY KEY, path TEXT, metadata BLOB NOT NULL)")
                for sql in OUTPUT_SCHEMA:
                    conn.execute(sql)
            else:
                self.run_id = prior[1]
        self.devices: tuple[str, ...] = ()

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    async def _call(self, path, payload=None):
        reply = await self.client.request(path, payload)
        self.files.save(reply.body)  # Persist the complete HTTP body BEFORE JSON decoding.
        receipt = {"http_status": reply.status, "response_ref": record_ref("CTBenchHTTP", digest(reply.body), reply.body),
                   "received_at": now(), "capture_truncated": reply.truncated, "error": reply.error}
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT INTO api_audit(path, metadata) VALUES (?, ?)", (path, canonical(receipt)))
        if reply.error or reply.truncated:
            return receipt, {}, reply.error or "RESPONSE_TOO_LARGE"
        try:
            body = strict_json(reply.body)
            if type(body) is not dict:
                raise ValueError("Expected API object")
            return receipt, body, None
        except (ValueError, RecursionError):
            return receipt, {}, "INVALID_RESPONSE"

    async def connect(self) -> dict:
        receipt, body, error = await self._call("/ip/health")
        if error or receipt["http_status"] != 200 or body.get("status") != "ok":
            raise ValueError("CTBench health check failed: " + (error or str(receipt["http_status"])))
        receipt, body, error = await self._call("/ip/api/agent/get_devices_list", {"question_id": self.question_number})
        devices = body.get("devices")
        if (error or receipt["http_status"] != 200 or body.get("status") != "success"
                or str(body.get("question_id")) != str(self.question_number) or not isinstance(devices, list)
                or not devices or not all(isinstance(item, str) and item and item.strip() == item for item in devices)
                or len(set(devices)) != len(devices) or body.get("device_count") != len(devices)):
            raise ValueError("CTBench question has no valid inventory; check the server data root and question ID")
        saved = canonical(sorted(devices))
        with closing(self._connect()) as conn, conn:
            prior = conn.execute("SELECT devices FROM session").fetchone()[0]
            if prior is not None and prior != saved:
                raise ValueError("CTBench topology changed; start a new run")
            conn.execute("UPDATE session SET devices = ?", (saved,))
        self.devices = tuple(sorted(devices))
        return self.inventory()

    def inventory(self):
        return {"status": "SUCCESS" if self.devices else "NOT_CONNECTED", "question_number": self.question_number,
                "devices": [item for item in self.devices if item not in self.denied_devices],
                "source": "CTBENCH_STATIC_REPLAY", "command_discovery": "UNAVAILABLE"}

    async def execute(self, device: str, command: str, *, request_id: str | None = None) -> dict:
        if not self.devices:
            return {"status": "NOT_CONNECTED"}
        if device not in self.devices or device in self.denied_devices:
            return {"status": "AUTHORIZATION_DENIED"}
        if (type(command) is not str or not command.strip() or len(command) > 1000
                or any(ord(c) < 32 for c in command)):
            return {"status": "INVALID_ARGUMENTS"}
        command = command.strip()
        identity = canonical({"question_number": self.question_number, "device_name": device, "command": command})
        if request_id is None:
            request_id = "ctbench:" + digest(canonical([self.run_id, json.loads(identity)]))[7:]
        if not valid_request_id(request_id):
            return {"status": "INVALID_ARGUMENTS"}
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("SELECT identity, result FROM query WHERE request_id = ?", (request_id,)).fetchone()
            if prior:
                if prior[0] != identity:
                    return {"status": "REQUEST_CONFLICT", "request_id": request_id}
                return self.lookup(request_id)
            if conn.execute("SELECT count(*) FROM query").fetchone()[0] >= self.max_queries:
                return {"status": "QUERY_BUDGET_EXHAUSTED"}
            conn.execute("INSERT INTO query VALUES (?, ?, NULL)", (request_id, identity))
        # Cancellation leaves a durable in-flight receipt. Never blindly dispatch it again.
        receipt, body, error = await self._call("/ip/api/agent/execute", json.loads(identity))
        status = error or {
            403: "AUTHORIZATION_DENIED", 404: "NOT_FOUND", 400: "INVALID_ARGUMENTS",
            422: "CAPTURE_MISSING" if body.get("reason") == "Simulated business logic error (File missing)" else "CLI_ERROR",
        }.get(receipt["http_status"], "HTTP_ERROR")
        valid = (body.get("device_name") == device and body.get("command_executed") == command
                 and type(body.get("result")) is str and type(body.get("vendor")) is str)
        if not error and receipt["http_status"] == 200:
            status = "SUCCESS" if valid and body.get("status") == "success" else "INVALID_RESPONSE"
        try:
            stdout = body.get("result", "").encode("utf-8") if type(body.get("result")) is str else b""
        except UnicodeError:
            stdout, status = b"", "INVALID_RESPONSE"
        self.files.save(stdout)
        self.files.save(b"")
        output_ref = record_ref("RawPayload", f"{request_id}:stdout", stdout)
        observation = {"request_id": request_id, "scope": {"device": device, "question_number": str(self.question_number)},
                       "command": command, "output_ref": output_ref, "status": status, "run_id": self.run_id}
        observation_ref = record_ref("CTBenchObservation", "ctbench-observation:" + digest(canonical(observation))[7:], canonical(observation))
        result = {"status": status, "request_id": request_id, "device": device, "command": command,
                  "vendor": body.get("vendor") if valid else None, "observation_ref": observation_ref,
                  "source": "CTBENCH_STATIC_REPLAY", "fact_status": "UNKNOWN", **receipt,
                  "output": {"request_id": request_id, "observation_ref": observation_ref, "scope": observation["scope"],
                             "capture_truncated": receipt["capture_truncated"], "tool_status": status,
                             "streams": {"stdout": {"ref": output_ref, "size_bytes": len(stdout)},
                                         "stderr": {"ref": record_ref("RawPayload", f"{request_id}:stderr", b""), "size_bytes": 0}},
                             "read_limit_bytes": 4096, "retain_limit_bytes": 2048}}
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE query SET result = ? WHERE request_id = ?", (canonical(result), request_id))
        return result

    def lookup(self, request_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT result FROM query WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            return {"status": "REQUEST_NOT_REGISTERED", "request_id": request_id}
        if row[0] is None:
            return {"status": "RECONCILE_REQUIRED", "request_id": request_id}
        result = json.loads(row[0])
        try:
            self.files.verify(result["response_ref"]["digest"])
            for stream in result["output"]["streams"].values():
                self.files.verify(stream["ref"]["digest"])
        except (ValueError, OSError):
            return {"status": "SOURCE_INVALID", "request_id": request_id}
        return result

    def output(self, request_id, operation="describe", **arguments):
        saved = self.lookup(request_id)
        manifest = saved.get("output")
        if not manifest:
            return {"status": saved["status"]}
        if operation == "describe":
            return {"status": "SUCCESS", **manifest}
        if operation == "retain" and saved["status"] != "SUCCESS":
            return {"status": "UNSUCCESSFUL_QUERY_IS_NOT_EVIDENCE"}
        reader = OutputReader(self, request_id, manifest)
        if operation not in {"read", "search", "retain", "selected"}:
            return {"status": "INVALID_ARGUMENTS"}
        try:
            return getattr(reader, operation)(**arguments)
        except (Rejected, ValueError, OSError) as exc:
            return {"status": exc.code if isinstance(exc, Rejected) else "SOURCE_INVALID"}
