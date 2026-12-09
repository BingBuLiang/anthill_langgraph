# Anthill R1-B Skill 检索与跨角色交付

旧的 `SkillSessionState.search` 要求整段自然语言查询是单个 Catalog 字符串的连续子串。Scoping 和 HVA 各自的会话也分别从空正文开始，交接只共享了注册表。

- **REPLACE** — Catalog 使用大小写归一、命名空间及下划线分词，结合 Skill ID、标题、摘要、已有标签、声明的别名和关键词。相关度排序由词项和短语匹配决定，相同得分按适用性及 Skill ID 稳定排序。弱匹配最多提供三个可用 ID 和描述。真正零匹配保留 `CATALOG_SEARCHED`，与非法参数、未知精确 ID 和正文加载区分。
- **ADD** — 同一会话可复用最近一次相同查询的匹配，Catalog 和适用条件变化重新核算。返回时根据当前加载状态构建条目。Trace 记录实际匹配数及是否复用。
- **REPLACE** — Scoping 正文经实际请求确认后，适用的原版本和 section 可经交接进入 GDA。HVA 从 GDA 已确认的正文中按 Assignment 适用性和本地投影上限复用。接收者先经自己的真实 SDK 投影，确认后默认只保留目录引用，可通过精确 ID 重新调出正文。
- **RETAIN** — 已有注册表、版本、单次和整体正文上限、加载配额、手动精确加载。搜索只提供目录线索，不计为新增正文或网络证据。网络授权、Evidence Receipt、Claim 和 REPORT 资格不随 Skill 迁移。

受保护测试通过 21 项，包含两条实际 Q37 查询、精确 ID、弱候选、零结果复用、GDA 与 HVA SDK 正文、Q37 第 13 次派发和原有 Skill 负例。新增重复零结果的真实 HVA 进展断言再次通过，同批为 2 passed。SDK 证据和 Trace 位于 `.anthill/ctbench/r1-free/b/` 与 `.anthill/ctbench/r1-free/b-progress/`。两批审计均为 External HTTP attempts 0、Real Provider requests 0、成本 USD 0。

执行入口为 `.venv/bin/python .anthill/ctbench/r1-free/guarded_pytest.py <audit.json> -q tests/integration/test_r1_skill_discovery.py tests/integration/test_r1_cross_scope_authorization.py tests/unit/test_skill_registry_and_session.py tests/diagnosis/hypothesis_verification/test_skill_orchestration.py`。直接检索命中及 SDK 正文存在为工程证据。真实 Agent 是否有效利用交接的领域知识需后续实验。
