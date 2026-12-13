"""Cold imports must work without incidental imports from earlier tests."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("module", [
    "anthill.host.permissions",
    "anthill.host.executor",
    "anthill.case.application",
    "anthill.reasoning.graph",
    "anthill.workbench.context_pack",
    "anthill.network.path_reconstruction",
    "anthill.topology.structural_assertions",
    "anthill.evidence.topology_sources",
])
def test_independent_import(module):
    subprocess.run(
        [sys.executable, "-B", "-c", f"import {module}"],
        cwd=Path(__file__).resolve().parents[2] / "src", check=True, timeout=30,
    )
