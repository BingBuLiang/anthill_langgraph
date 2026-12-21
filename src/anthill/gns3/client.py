"""Bounded read-only HTTP transport for the GNS3 v3 controller API."""

from __future__ import annotations

import asyncio
import json
import math
import re
import threading
from dataclasses import dataclass
from http.client import HTTPException, IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_AUTH_PATH = "/v3/access/users/authenticate"
_MAX_AUTH_RESPONSE_BYTES = 1024 * 1024
_PROJECT_ID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_ALLOWED_GET_PATHS = (
    re.compile(r"/v3/version"),
    re.compile(r"/v3/projects"),
    re.compile(rf"/v3/projects/{_PROJECT_ID}/nodes"),
    re.compile(rf"/v3/projects/{_PROJECT_ID}/links"),
    re.compile(r"/v3/templates"),
)


@dataclass(frozen=True, slots=True)
class HttpReply:
    """Raw reply for one read-only request; errors never carry credentials or tokens."""

    status: int
    body: bytes
    truncated: bool = False
    error: str | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Gns3Client:
    """JWT-authenticated GET-only client. Credentials and token stay inside the object."""

    def __init__(
        self,
        endpoint: str = "http://127.0.0.1:3080",
        *,
        username: str,
        password: str,
        timeout: float = 30.0,
        max_response_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        url = urlsplit(endpoint)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in {"", "/"}
        ):
            raise ValueError("GNS3 server must be an HTTP(S) origin, without credentials or a path")
        if (
            not isinstance(username, str)
            or not username
            or not isinstance(password, str)
            or not password
        ):
            raise ValueError("GNS3 credentials are required")
        if (
            not math.isfinite(timeout)
            or timeout <= 0
            or type(max_response_bytes) is not int
            or max_response_bytes < 1024
        ):
            raise ValueError("Invalid GNS3 transport limits")
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.max_response_bytes = max_response_bytes
        self._username = username
        self._password = password
        self._token: str | None = None
        self._auth_lock = threading.Lock()
        # Ignore ambient proxy settings and never follow redirects with the token attached.
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def __repr__(self) -> str:
        return f"Gns3Client(endpoint={self.endpoint!r})"

    async def authenticate(self) -> bool:
        """Exchange credentials for a bearer token; ``False`` on any auth failure."""
        return await asyncio.to_thread(self._authenticate_sync) is not None

    async def get(self, path: str) -> HttpReply:
        """GET an allowlisted read-only controller path."""
        if not any(pattern.fullmatch(path) for pattern in _ALLOWED_GET_PATHS):
            raise ValueError("Unknown GNS3 endpoint")
        return await asyncio.to_thread(self._get_sync, path)

    def _authenticate_sync(self) -> str | None:
        with self._auth_lock:
            if self._token is not None:
                return self._token
            payload = json.dumps(
                {"username": self._username, "password": self._password}
            ).encode()
            request = Request(
                self.endpoint + _AUTH_PATH,
                data=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    body = response.read(_MAX_AUTH_RESPONSE_BYTES + 1)
            except (TimeoutError, URLError, OSError, HTTPException):
                return None
            if len(body) > _MAX_AUTH_RESPONSE_BYTES:
                return None
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                return None
            token = data.get("access_token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token:
                return None
            self._token = token
            return token

    def _get_sync(self, path: str) -> HttpReply:
        token = self._token or self._authenticate_sync()
        if token is None:
            return HttpReply(0, b"", error="AUTH_FAILED")
        reply = self._get_with_token(path, token)
        if reply.status == 401:
            with self._auth_lock:
                self._token = None
            token = self._authenticate_sync()
            if token is None:
                return HttpReply(0, b"", error="AUTH_FAILED")
            reply = self._get_with_token(path, token)
        return reply

    def _get_with_token(self, path: str, token: str) -> HttpReply:
        request = Request(
            self.endpoint + path,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        parts: list[bytes] = []
        size = 0
        status = 0
        try:
            try:
                response = self._opener.open(request, timeout=self.timeout)
            except HTTPError as exc:
                response = exc  # 4xx/5xx and refused redirects are replies, not successes.
            with response:
                status = response.code
                while size <= self.max_response_bytes:
                    read = getattr(response, "read1", response.read)
                    chunk = read(min(65536, self.max_response_bytes + 1 - size))
                    if not chunk:
                        if getattr(response, "length", None) not in (None, 0):
                            return HttpReply(status, b"".join(parts), error="CONNECTION_FAILED")
                        return HttpReply(status, b"".join(parts))
                    parts.append(chunk)
                    size += len(chunk)
                # Preserve the extra byte that established the overflow.
                return HttpReply(status, b"".join(parts), truncated=True)
        except (TimeoutError, URLError, OSError, HTTPException) as exc:
            if isinstance(exc, IncompleteRead) and exc.partial:
                parts.append(exc.partial)
            reason = getattr(exc, "reason", exc)
            return HttpReply(
                status,
                b"".join(parts),
                error="TIMEOUT" if isinstance(reason, TimeoutError) else "CONNECTION_FAILED",
            )
