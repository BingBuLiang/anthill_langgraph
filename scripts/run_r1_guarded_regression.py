"""Run the Anthill offline suite with both real HTTP transports guarded."""
import json
import os
from pathlib import Path
import socket
import sys

import httpx
import pytest

def main():
    for key in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHILL_C2_P0_EXPORT",
                "SCP_WIRE_EXPORT", "ANTHILL_E0_WORLD_EXPORT"):
        os.environ.pop(key, None)
    os.environ["ANTHILL_LIVE_LAB"] = "0"
    attempts = []


    def reject_egress(event, args):
        if event == "socket.connect" and args[0].family != socket.AF_UNIX:
            attempts.append("socket.connect")
            raise AssertionError("Offline validation blocked a socket connection")


    def guarded(self, request):
        attempts.append("http")
        raise AssertionError("Offline validation requires an explicitly mocked HTTP transport")


    async def guarded_async(self, request):
        return guarded(self, request)


    sys.addaudithook(reject_egress)
    httpx.HTTPTransport.handle_request = guarded
    httpx.AsyncHTTPTransport.handle_async_request = guarded_async
    source = Path(__file__).resolve().parents[1] / "src"
    os.environ["PYTHONPATH"] = str(source)
    sys.path.insert(0, str(source.parent))
    sys.path.insert(0, str(source))
    from anthill.host import loop

    assert Path(loop.__file__).resolve() == source / "anthill" / "host" / "loop.py"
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


if __name__ == "__main__":
    main()
