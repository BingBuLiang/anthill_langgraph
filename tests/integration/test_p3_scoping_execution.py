"""P3 Scoping investigation through the production SDK and SQLite paths."""

import json

import test_runtime_p01 as runtime

from gda_fixtures import sdk_feedback

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.paths import PathResult
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment

COMMAND = "display lldp neighbor"
AUTHORIZED = ("SW1", "SW2", "SW3")
CAPTURES = {
    "SW1": "Local port  Remote system  Remote port\nGi0/1       SW2            Gi0/1\n",
    "SW2": ("Local port  Remote system  Remote port\n"
            "Gi0/1       SW1            Gi0/1\nGi0/2       SW3            Gi0/1\n"),
    "SW3": ("Local port  Remote system  Remote port\n"
            "Gi0/1       SW2            Gi0/2\nGi0/2       NEARBY-SW4     unknown\n"),
}

