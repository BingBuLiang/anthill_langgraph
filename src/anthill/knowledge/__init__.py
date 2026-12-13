r"""``anthill.knowledge``：L1 结构化领域知识。

当前最外层只暴露协议知识模型（P1）：一份带版本、可校验、可被 L1 各层消费的
协议域知识。它是“事实”的编排层，不是新的规则引擎——真值判定、证据覆盖与授权
决策仍全部由既有 Capability 和 Policy 组件负责。

协议知识的消费者：

- ``anthill.entrypoints.interpretation``：从症状 / 上下文文本推断 $\Pi$；
- ``anthill.network.capabilities``：校验能力声明的协议域词汇表与知识模型一致。
"""

from anthill.knowledge.protocols import (
    DEFAULT_SCHEMA_VERSION,
    ForensicLead,
    ProtocolDomainKnowledge,
    ProtocolKnowledgeRegistry,
    forensics_for,
    get_protocol,
    knowledge_for_domains,
    known_domains,
    object_types_for,
    operations_for,
    protocol_acronyms,
    protocol_knowledge_for_text,
    register_protocol,
    relation_types_for,
    schema_version,
    validate_protocol_vocabulary,
)

__all__ = [
    "DEFAULT_SCHEMA_VERSION",
    "ForensicLead",
    "ProtocolDomainKnowledge",
    "ProtocolKnowledgeRegistry",
    "forensics_for",
    "get_protocol",
    "known_domains",
    "knowledge_for_domains",
    "object_types_for",
    "operations_for",
    "protocol_acronyms",
    "protocol_knowledge_for_text",
    "register_protocol",
    "relation_types_for",
    "schema_version",
    "validate_protocol_vocabulary",
]
