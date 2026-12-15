"""Cold imports must work without incidental imports from earlier tests."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("module", [
    "anthill.host.policy",
    "anthill.host.executor",
    "anthill.entrypoints.application",
    "anthill.reasoning.graph",
    "anthill.context.projection",
    "anthill.topology.query",
    "anthill.evidence.sources",
    "anthill.evidence.tools",
    "anthill.network.tools",
    "anthill.communication.tools",
    "anthill.context.tools",
    "anthill.reasoning.tools",
    "anthill.topology.tools",
    "anthill.case.tools",
    "anthill.host.tools",
])
def test_independent_import(module):
    subprocess.run(
        [sys.executable, "-B", "-c", f"import {module}"],
        cwd=Path(__file__).resolve().parents[2] / "src", check=True, timeout=30,
    )
