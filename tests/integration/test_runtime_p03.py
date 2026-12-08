"""Assignment lifecycle tests using SQLite, the Case application and the real SDK."""

import json

import httpx
import pytest
from test_runtime_p01 import PREFIX, SCOPING, completion, events, run_case, tools_reply

from anthill.case.diagnosis_trace import DiagnosisTrace, recover_diagnosis_trace
from anthill.case.orchestration.verification_runner import VerificationRunner
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")
