"""Offline tests for the bounded read-only GNS3 v3 client."""

from __future__ import annotations

import json

import pytest
from gns3_fakes import FakeGns3Server, unused_port

from anthill.gns3.client import Gns3Client

PROJECT_ID = "11111111-1111-1111-1111-111111111111"


def _client(server: FakeGns3Server, **kwargs) -> Gns3Client:
    return Gns3Client(server.url, username="admin", password="secret", timeout=5, **kwargs)


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://127.0.0.1:3080",
        "http://admin:secret@127.0.0.1:3080",
        "http://127.0.0.1:3080/v3",
        "http://127.0.0.1:3080?x=1",
        "http://127.0.0.1:3080#frag",
        "not-a-url",
    ],
)
def test_rejects_non_origin_endpoints(endpoint: str) -> None:
    with pytest.raises(ValueError):
        Gns3Client(endpoint, username="admin", password="secret")


def test_rejects_empty_credentials_and_bad_limits() -> None:
    with pytest.raises(ValueError):
        Gns3Client("http://127.0.0.1:3080", username="", password="secret")
    with pytest.raises(ValueError):
        Gns3Client("http://127.0.0.1:3080", username="admin", password="")
    with pytest.raises(ValueError):
        Gns3Client("http://127.0.0.1:3080", username="admin", password="secret", timeout=0)
    with pytest.raises(ValueError):
        Gns3Client(
            "http://127.0.0.1:3080", username="admin", password="secret", max_response_bytes=10,
        )


def test_repr_hides_credentials() -> None:
    client = Gns3Client(
        "http://127.0.0.1:3080", username="admin", password="top-secret-password",
    )
    text = repr(client)
    assert "top-secret-password" not in text
    assert "admin" not in text
    assert "127.0.0.1:3080" in text


async def test_unknown_or_write_paths_never_reach_the_network() -> None:
    client = Gns3Client("http://127.0.0.1:1", username="admin", password="secret", timeout=1)
    for path in (
        "/v3/projects/x/nodes",
        f"/v3/projects/{PROJECT_ID}/nodes/1/start",
        "/v3/access/users/authenticate",
        "/v3/projects?x=1",
        f"/v3/projects/{PROJECT_ID}/nodes/../links",
    ):
        with pytest.raises(ValueError):
            await client.get(path)


async def test_authenticates_once_and_sends_bearer_on_get() -> None:
    server = FakeGns3Server().start()
    try:
        server.add_project("tests", PROJECT_ID)
        client = _client(server)
        reply = await client.get("/v3/projects")
        assert reply.status == 200 and reply.error is None and not reply.truncated
        assert json.loads(reply.body)[0]["name"] == "tests"
        version = await client.get("/v3/version")
        assert json.loads(version.body) == {"version": "3.0.6"}
        assert server.auth_calls == 1
        assert server.requests[0] == ("POST", "/v3/access/users/authenticate")
        assert [path for method, path in server.requests if method == "GET"] == [
            "/v3/projects", "/v3/version",
        ]
    finally:
        server.stop()


async def test_bad_credentials_fail_closed_without_leaking() -> None:
    server = FakeGns3Server().start()
    try:
        client = Gns3Client(server.url, username="admin", password="wrong-password", timeout=5)
        reply = await client.get("/v3/projects")
        assert reply.status == 0 and reply.error == "AUTH_FAILED"
        assert server.auth_calls == 1
        assert "wrong-password" not in repr(reply)
        assert "wrong-password" not in repr(client)
    finally:
        server.stop()


async def test_expired_token_triggers_single_reauth() -> None:
    server = FakeGns3Server().start()
    try:
        server.add_project("tests", PROJECT_ID)
        client = _client(server)
        first = await client.get("/v3/projects")
        assert first.status == 200 and server.auth_calls == 1
        server.expire_tokens()
        second = await client.get("/v3/projects")
        assert second.status == 200 and second.error is None
        assert server.auth_calls == 2
        # Later requests reuse the refreshed token.
        third = await client.get("/v3/projects")
        assert third.status == 200 and server.auth_calls == 2
    finally:
        server.stop()


async def test_failed_reauth_returns_auth_failed() -> None:
    server = FakeGns3Server().start()
    try:
        server.add_project("tests", PROJECT_ID)
        client = _client(server)
        assert (await client.get("/v3/projects")).status == 200
        server.expire_tokens()
        server.password = "rotated"
        reply = await client.get("/v3/projects")
        assert reply.error == "AUTH_FAILED" and reply.status == 0
        assert server.auth_calls == 2
        assert "secret" not in repr(reply)
    finally:
        server.stop()


async def test_redirects_are_not_followed() -> None:
    server = FakeGns3Server().start()
    try:
        server.add_project("tests", PROJECT_ID)
        server.redirect_paths.add("/v3/version")
        client = _client(server)
        reply = await client.get("/v3/version")
        assert reply.status == 302
        assert [path for method, path in server.requests if method == "GET"] == ["/v3/version"]
    finally:
        server.stop()


async def test_oversized_response_is_truncated_and_flagged() -> None:
    server = FakeGns3Server().start()
    try:
        server.oversized_paths.add("/v3/projects")
        server.oversized_body = b"x" * 4096
        client = _client(server, max_response_bytes=1024)
        reply = await client.get("/v3/projects")
        assert reply.status == 200 and reply.truncated is True and reply.error is None
        assert len(reply.body) == 1025
    finally:
        server.stop()


async def test_unreachable_server_reports_auth_failed() -> None:
    client = Gns3Client(
        f"http://127.0.0.1:{unused_port()}", username="admin", password="secret",
        timeout=0.5,
    )
    reply = await client.get("/v3/projects")
    assert reply.error == "AUTH_FAILED"
