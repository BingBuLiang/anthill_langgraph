r"""语义能力档（Semantics Profile）的公开入口。

本包只声明“已安装的语义求值器被允许主张什么”，自身不执行任何语义求值。
对外暴露三类对象：

- `SemanticsProfile` 及其组成（`ProfileScope`、`ParserCompatibility`、
  `SemanticImplementation`）：由 YAML 声明的不可变逻辑档；
- `SemanticModelDescriptor`：**代码侧**受信契约，描述某个已安装求值器的
  真实能力，不能通过编辑 YAML 扩展；
- `SemanticsProfileRegistry` 与 `ProfileResolution`：按平台版本、parser、
  谓词、地址族与阶段做精确匹配、失败即拒绝的解析入口。

三者关系是双向约束：YAML 档声明能力边界，代码侧描述符声明实现边界，
两者必须相互 `accepts` 才允许判定。给 YAML 增加一个版本号本身
**不构成**语义等价证明，仍需外部一致性测试背书。
"""

from .profiles import (
    ParserCompatibility,
    ProfileResolution,
    ProfileScope,
    SemanticImplementation,
    SemanticModelDescriptor,
    SemanticsProfile,
    SemanticsProfileRegistry,
)

__all__ = [
    "ParserCompatibility",
    "ProfileResolution",
    "ProfileScope",
    "SemanticImplementation",
    "SemanticModelDescriptor",
    "SemanticsProfile",
    "SemanticsProfileRegistry",
]
