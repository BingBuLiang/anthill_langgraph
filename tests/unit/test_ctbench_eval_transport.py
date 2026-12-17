"""Test the transport handoff with fake DNS and fake HTTP; no real sockets dispatched."""

import asyncio
import json
import os
import subprocess
import sys

import pytest

from scripts.ctbench_eval.__main__ import _check_archive, _environment, _intercept
from scripts.ctbench_eval.wire import Rejected, SendGate


def test_exercised_resolver_propagates_only_bound_request_context():
    # Run separately because the real audit hook is process-wide and nonremovable.
    source = """
import asyncio, socket, sys, threading
from scripts.ctbench_eval.__main__ import _TRANSPORT, _resolver_context, _socket_audit
from scripts.ctbench_eval.wire import Rejected
thread=threading.get_ident()
calls=[]
def fake(host,port,family=0,kind=0,proto=0,flags=0):
    sys.audit('socket.getaddrinfo', host, port, family, kind, proto)
    assert threading.get_ident()!=thread
    calls.append((host,port,_TRANSPORT.get()))
    return []
socket.getaddrinfo=fake
sys.addaudithook(_socket_audit)
async def denied(coroutine):
    try: await coroutine
    except Rejected: return
    raise AssertionError('unauthorized DNS was accepted')
async def main():
    loop=asyncio.get_running_loop()
    token=_TRANSPORT.set(True)
    try:
        await denied(loop.getaddrinfo('api.deepseek.com',443))  # original drops context
        with _resolver_context():
            await loop.getaddrinfo('api.deepseek.com',443)
            await denied(loop.getaddrinfo('outside.invalid',443))
            await denied(loop.getaddrinfo('api.deepseek.com',80))
    finally:
        _TRANSPORT.reset(token)
    with _resolver_context():
        await denied(loop.getaddrinfo('api.deepseek.com',443))
    assert calls==[('api.deepseek.com',443,True)]
asyncio.run(main())
"""
    subprocess.run([sys.executable, "-B", "-c", source], check=True, timeout=30)


def test_proxy_removed_and_wrong_provider_denied(tmp_path, monkeypatch):
    env = tmp_path / "synthetic.env"
    env.write_text("OPENAI_BASE_URL=https://api.deepseek.com/v1\nOPENAI_API_KEY=synthetic")
    # Keep process environment changes local to this test.
    for key in (
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "ANTHILL_DEEPSEEK_THINKING",
        "ANTHILL_DIAGNOSE",
        "ANTHILL_PAPER_PREFETCH",
        "TRACE_ACTION_TAGS",
    ):
        monkeypatch.setenv(key, "test-placeholder")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setenv("all_proxy", "http://proxy.invalid")
    assert _environment(env, dry=True) == "offline-dry-run-not-a-provider-credential"
    assert "HTTPS_PROXY" not in os.environ and "all_proxy" not in os.environ
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.invalid")
    with pytest.raises(ValueError, match="approved"):
        _environment(env, dry=True)


def test_redirect_is_never_followed():
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("openai")
    targets = []

    def synthetic(req):
        targets.append(str(req.url))
        return httpx.Response(302, headers={"Location": "https://unauthorized.invalid/target"})

    records = []
    endpoint = "https://api.deepseek.com/v1/chat/completions"
    body = {
        "model": "deepseek-flash",
        "messages": [{"role": "user", "content": "Synthetic measurement"}],
        "max_tokens": 6000,
        "thinking": {"type": "disabled"},
        "temperature": 0,
    }

    async def run():
        with _intercept(SendGate(records.append, "test"), dry=False):
            async with httpx.AsyncClient(transport=httpx.MockTransport(synthetic)) as client:
                with pytest.raises(Rejected, match="UNSUCCESSFUL"):
                    await client.post(
                        endpoint,
                        json=body,
                        headers={"authorization": "Bearer test"},
                        follow_redirects=True,
                    )

    asyncio.run(run())
    assert targets == [endpoint]
    assert records[-1] == {"dispatch": 1, "http": 302}


def test_initialize_sdk_archive_differs_from_native_history(tmp_path):
    run = tmp_path / "run"
    sdk = run / "sdk"
    sdk.mkdir(parents=True)
    wire = run / "wire.jsonl"
    wire.write_text(json.dumps(dict(dispatch=1, sha256="digest", bytes=12)) + "\n")
    path = sdk / "0001-request.json"
    base = dict(body_sha256="digest", body_bytes=12)

    def archive(components):
        path.write_text(json.dumps(dict(**base, components=components)))
        return _check_archive(run, wire)

    assert archive({"raw_window_bytes": 0})["archive_check_pass"]
    assert archive({"wire_raw_window_bytes": 0, "task_bytes": 1})["archive_check_pass"]
    assert not archive({"raw_window_bytes": 0, "task_bytes": 1})["archive_check_pass"]
    assert not archive({"raw_window_bytes": 1})["archive_check_pass"]


def test_explicit_proxy_routes_only_to_pinned_local_address(monkeypatch, tmp_path):
    from scripts.ctbench_eval.__main__ import (
        _PROXY,
        _TRANSPORT,
        _local_proxy,
        _socket_audit,
    )

    monkeypatch.setenv("HTTP_PROXY", "http://rejected.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    monkeypatch.setenv("NO_PROXY", "api.deepseek.com")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-placeholder")
    dotenv = tmp_path / "synthetic.env"
    dotenv.write_text("")
    route = _local_proxy()
    assert route == ("127.0.0.1", 7890)
    _environment(dotenv, dry=True, proxy=route)
    assert os.environ["https_proxy"] == "http://127.0.0.1:7890"
    assert "HTTP_PROXY" not in os.environ and "NO_PROXY" not in os.environ
    target = _PROXY.set(route)
    active = _TRANSPORT.set(True)
    try:
        _socket_audit("socket.connect", (None, route))
        _socket_audit("socket.getaddrinfo", (b"127.0.0.1", "7890"))
        for address in (("127.0.0.2", 7890), ("127.0.0.1", 443)):
            with pytest.raises(Rejected, match="UNAUTHORIZED_CONNECT"):
                _socket_audit("socket.connect", (None, address))
        with pytest.raises(Rejected, match="UNAUTHORIZED_DNS"):
            _socket_audit("socket.getaddrinfo", ("api.deepseek.com", 443))
    finally:
        _TRANSPORT.reset(active)
        _PROXY.reset(target)
    with pytest.raises(Rejected, match="UNAUTHORIZED_NETWORK"):
        _socket_audit("socket.connect", (None, route))


@pytest.mark.parametrize(
    "value",
    [
        "http://proxy.example:7890",
        "http://172.1.0.2:7890",
        "http://user:password@127.0.0.1:7890",
        "https://127.0.0.1:7890",
        "http://127.0.0.1:7890/private",
    ],
)
def test_proxy_rejects_remote_or_ambiguous_configuration(monkeypatch, value):
    from scripts.ctbench_eval.__main__ import _local_proxy

    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", value)
    with pytest.raises(ValueError, match="local HTTP"):
        _local_proxy()
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    with pytest.raises(ValueError, match="unambiguous"):
        _local_proxy()
