# Anthill P3 S6-C · 二层验证知识

前置检查点 `0b3884f`。最新真实 Q1 的双端 `display vlan` 给出了相关 VLAN 与 Eth-Trunk 的本地 tagged 成员关系以及回显的本地状态。`display ip interface brief` 给出 VLANIF 的局部运行状态。没有双端 `display interface brief`，也没有相关 VLAN 实例的转发状态、完整路径对应或 VRRP 通告到达及处理记录。原 REPORT 写出的二层竞争解释排除超出了这些回显可支持的范围。

**REPLACE** · 既有 `diagnostic.l2_adjacency` 升至 1.1.0，区分 VLAN 成员和标记、逻辑与物理状态、Eth-Trunk 选中成员、STP 实例和实际转发。按回显图例解释 `up(sd)`。如果图例将 `(sd)` 定义为 STP 丢弃状态，该标记仍需结合相关 VLAN 的实例解释。单个成员被阻断也可能与聚合可用同时成立。既有 `diagnostic.vrrp` 升至 1.2.0，区分通告没有到达与通告到达后未被接受。

**RETAIN** · 现有只读命令权限、Parser 和 Topology 提取入口。两项 Skill 通过生产 `learn` 加载，不新增命令序列或协议特定的 Host 裁决。

带图例的厂商样例与实例判定参考。[Huawei HCIE-Datacom Lab Guide](https://cios.deltelecom.ru/Huawei_Distribs/HCIA-HCIP-HCIE/HCIE-Datacom%20V1.0%20Lab%20Guide.pdf#page=24) · [Huawei VLAN 通信诊断中的 STP 实例](https://info.support.huawei.com/network/ptmngsys/Web/tsrev_s/en/content/s/06_edesk_VLAN_Cannot_Communicate/edesk_VLAN_Cannot_Communicate_edesk004.html)

`test_l2_skill_preserves_local_facts_and_delivery_uncertainty` 两个合成对照均通过。两例都有 tagged 成员，一例标出实例丢弃，另一例有更强的局部聚合状态观测。实际 HVA SDK 接收两项 Skill，经 Gateway 读取接口回显，非法命令被拦截。Mock 按材料表达局部 Claim 为 `SUPPORTED`，完整机制分别为 `UNDETERMINED` 与 `PROVISIONAL`，两份 REPORT 均保存并交付，完整 RCA 的独立支持资格未授予。合成样例验证认识可被表达及保存。真实模型的因果判别待实验。

```sh
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short \
  tests/integration/test_p3_s6_cognitive_integrity.py --basetemp=.anthill/ctbench/p3-s6-free/s6-c
```

定向 **2 passed**。真实 Provider 请求 0 次，费用 USD 0，SDK 由 MockTransport 消费并额外禁止真实 HTTP transport。实现提交号见综合报告。
