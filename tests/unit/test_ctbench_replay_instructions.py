"""The execution contract is replay-wide, not a benchmark answer hint."""
import asyncio
from types import SimpleNamespace

import pytest

from scripts import run_ctbench_indexed as runner


@pytest.mark.parametrize("role", ["diagnosis.scoping", "diagnosis.general", "diagnosis.verifier"])
def test_static_replay_instructions(monkeypatch, role):
    def original():
        return "rebuilt verifier prompt"

    call = SimpleNamespace(instructions=original)
    monkeypatch.setattr(runner, "verification_model_call", SimpleNamespace(get=lambda: call))

    async def get_instructions(self, sent_role, instructions, messages, tools):
        assert sent_role == role
        return call.instructions() if role == "diagnosis.verifier" else instructions

    monkeypatch.setattr(runner.OpenAIStructuredModel, "propose_tools", get_instructions)
    model = object.__new__(runner.StaticReplayModel)
    instructions = asyncio.run(model.propose_tools(role, "base", [], []))
    prefix = original() if role == "diagnosis.verifier" else "base"
    suffix = runner.CONCLUDE_GUIDANCE if role == "diagnosis.general" else ""
    assert instructions == prefix + runner.DEFAULT_REPLAY_GUIDANCE + suffix
    assert call.instructions is original


def test_indexed_replay_guidance_matches_no_raw_contract():
    guidance = runner.DEFAULT_REPLAY_GUIDANCE
    assert "do not use look to search or restore raw output" in guidance
    assert "An archive locator or topology ID is not a delivered fact" in guidance
    assert "choose a different authorized capture" in guidance
    assert "Revisit archived stdout" not in guidance
