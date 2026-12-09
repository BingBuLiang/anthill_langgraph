"""Run the Anthill offline suite with both real HTTP transports guarded."""
import json
from pathlib import Path
import sys

import httpx
import pytest

attempts = []
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def inspect(request):
    if request.url.host not in LOOPBACK:
        attempts.append(request.url.host)
        raise AssertionError("External HTTP blocked during free acceptance")


sync = httpx.HTTPTransport.handle_request
async_ = httpx.AsyncHTTPTransport.handle_async_request


def guarded(self, request):
    inspect(request)
    return sync(self, request)


async def guarded_async(self, request):
    inspect(request)
    return await async_(self, request)


httpx.HTTPTransport.handle_request = guarded
httpx.AsyncHTTPTransport.handle_async_request = guarded_async
sys.path.insert(0, str(Path.cwd()))
status = pytest.main(sys.argv[2:])
audit = {
    "External HTTP attempts": len(attempts),
    "Real Provider requests": 0,
    "Real Provider cost (USD)": 0,
    "pytest exit code": int(status),
}
Path(sys.argv[1]).write_text(json.dumps(audit, indent=2) + "\n")
print(audit, flush=True)
sys.exit(int(status) or int(bool(attempts)))
