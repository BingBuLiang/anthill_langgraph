"""Exercise the shared cognition tools through the production SDK and journal."""

import json
from datetime import UTC, datetime

import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
from anthill.network.environment import LabEnvironment

