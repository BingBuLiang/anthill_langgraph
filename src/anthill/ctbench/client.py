"""Small bounded HTTP transport for server_clean_c.py; no device-output parsing."""
import asyncio
from dataclasses import dataclass
import json
import math
from http.client import HTTPException, IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True, slots=True)
class HTTPReply:
    status: int
    body: bytes
    truncated: bool = False
    error: str | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CTBenchClient:
    def __init__(self, endpoint="http://127.0.0.1:8030", *, timeout=30.0, max_response_bytes=16 * 1024 * 1024):
        url = urlsplit(endpoint)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.path not in {"", "/"}):
            raise ValueError("CTBench server must be an HTTP(S) origin, without credentials or a path")
        if not math.isfinite(timeout) or timeout <= 0 or type(max_response_bytes) is not int or max_response_bytes < 1024:
            raise ValueError("Invalid CTBench transport limits")
        self.endpoint, self.timeout, self.max_response_bytes = endpoint.rstrip("/"), timeout, max_response_bytes

    async def request(self, path: str, payload: dict | None = None) -> HTTPReply:
        if path not in {"/ip/health", "/ip/api/agent/get_devices_list", "/ip/api/agent/execute"}:
            raise ValueError("Unknown CTBench endpoint")
        return await asyncio.to_thread(self._request, path, payload)

    def _request(self, path, payload):
        request = Request(self.endpoint + path, data=json.dumps(payload).encode() if payload is not None else None,
                          headers={"Content-Type": "application/json", "Accept": "application/json"},
                          method="POST" if payload is not None else "GET")
        parts: list[bytes] = []
        size = 0
        status = 0
        try:
            try:
                response = build_opener(_NoRedirect()).open(request, timeout=self.timeout)
            except HTTPError as exc:
                response = exc  # 403/422 are archived API replies, not successful observations.
            with response:
                status = response.code
                while size <= self.max_response_bytes:
                    read = getattr(response, "read1", response.read)
                    chunk = read(min(65536, self.max_response_bytes + 1 - size))
                    if not chunk:
                        if getattr(response, "length", None) not in (None, 0):
                            return HTTPReply(status, b"".join(parts), error="CONNECTION_FAILED")
                        return HTTPReply(status, b"".join(parts))
                    parts.append(chunk)
                    size += len(chunk)
                # Preserve even the extra byte that established the overflow.
                return HTTPReply(status, b"".join(parts), truncated=True)
        except (TimeoutError, URLError, OSError, HTTPException) as exc:
            if isinstance(exc, IncompleteRead) and exc.partial:
                parts.append(exc.partial)
            reason = getattr(exc, "reason", exc)
            return HTTPReply(status, b"".join(parts), error=(
                "TIMEOUT" if isinstance(reason, TimeoutError) else "CONNECTION_FAILED"
            ))
