"""End-to-end SDO-P3 OSPF MTU-mismatch vertical slice & adversarial isolation tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from anthill.contracts.enums import CaseStatus

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "sdo-p3-ospf"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "f" * 64

NEIGH_OUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "ExStart/-", "ifaceName": "eth0"}]}}
)
CE_IF_OUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "mtu": 1500, "area": "0.0.0.0"}}}
)
ISP_IF_OUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "mtu": 1400, "area": "0.0.0.0"}}}
)


def _fake_ospf_mtu_docker(tmp_path: Path) -> Path:
    script = tmp_path / "fake_docker_p3.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"NEIGH = {NEIGH_OUT!r}\n"
        f"CE_IF = {CE_IF_OUT!r}\n"
        f"ISP_IF = {ISP_IF_OUT!r}\n"
        "args = sys.argv[1:]\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'info':\n"
        "    print(json.dumps('eng-p3'))\n"
        "    sys.exit(0)\n"
        "if cmd == 'ps':\n"
        f"    for n in ['ce', 'isp']:\n"
        f"        print(json.dumps([f'clab-{LAB}-' + n, {LAB!r}, n]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'inspect':\n"
        "    cname = args[-1]\n"
        "    node = cname.split('-')[-1]\n"
        f"    print(json.dumps([{CONTAINER_ID!r}, '/' + cname, "
        f"'frrouting/frr:8.4', 'running', {LAB!r}, node]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'exec':\n"
        "    cli = args[-1]\n"
        "    if 'neighbor' in cli:\n"
        "        sys.stdout.write(NEIGH)\n"
        "    elif 'interface' in cli:\n"
        "        # Alternate CE / ISP fixture via call counter file\n"
        f"        marker = {str(tmp_path / 'if_calls.txt')!r}\n"
        "        count = 0\n"
        "        try:\n"
        "            count = int(open(marker).read().strip())\n"
        "        except FileNotFoundError:\n"
        "            pass\n"
        "        open(marker, 'w').write(str(count + 1))\n"
        "        sys.stdout.write(CE_IF if count == 0 else ISP_IF)\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script

