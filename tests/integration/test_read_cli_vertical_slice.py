"""End-to-end vertical slice for SDO-P1 read_cli through VerificationCaseApplication."""

from __future__ import annotations

import json
from typing import TypeVar

from pydantic import BaseModel

from anthill.contracts.enums import CaseStatus

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "sdo-p1-e2e"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "d" * 64
NODES = frozenset({"CE", "ISP"})

OSPF_NEIGHBOR_OUTPUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "Init/DROther", "ifaceName": "eth0"}]}}
)
OSPF_IFACE_OUTPUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "helloInterval": 10, "deadInterval": 40}}}
)

