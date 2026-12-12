"""Controlled inputs for pre-typed Scoping archives only."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def typed_archive_handoff(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import run_p3_stabilization_replay as transport

    read = transport.sdk_record

    def controlled_input(directory, index, direction):
        record = read(directory, index, direction)
        if direction == "response":
            for call in record["body"]["choices"][0]["message"].get("tool_calls", ()):
                function = call["function"]
                if function["name"] == "handoff":
                    old = json.loads(function["arguments"])
                    if "sufficiency" in old:
                        # Historical prose lacks typed sources. Never assert it as observed.
                        function["arguments"] = json.dumps(
                            {
                                "handoff_readiness": "PARTIAL",
                                "limitations": [*old["limitations"], *old["unresolved"]],
                            }
                        )
        return record

    monkeypatch.setattr(transport, "sdk_record", controlled_input)
