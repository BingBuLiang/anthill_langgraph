"""Compare the assembled investigation prompts offline, without model calls."""

from unittest.mock import Mock

from anthill.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel


def test_shared_decision_guidance_in_system_messages():
    roles = AgentRoleRegistry.from_package()
    counter = Mock(return_value=100)
    backend = OpenAIStructuredModel(
        Mock(), roles=roles, api_key=None, base_url=None, model=None,
        provider_input_token_count=counter,
    )
    heading = "## 调查过程中的信息表达"
    sections = set()
    for role_id, focus in (
        ("diagnosis.general", "候选机制"),
        ("diagnosis.verifier", "受托假设版本"),
        ("diagnosis.scoping", "物理连接"),
    ):
        role = roles.get(role_id)
        backend.measure(role, {}, [], 100_000)
        messages, _ = counter.call_args.args
        assert messages[0] == {"role": "system", "content": role.instructions}
        assert role.instructions.count(heading) == 1
        common, specific = role.instructions.split(heading)[1].split("### 本角色的表达重点")
        sections.add(common)
        assert focus in specific
        for tag in ("assessment", "gap", "plan"):
            assert f"<{tag}>" in specific

    (guidance,) = sections
    for tag in ("assessment", "gap", "plan"):
        assert guidance.count(f"</{tag}>") == 1
        assert f"<{tag}>" in guidance.split(f"</{tag}>")[0]
