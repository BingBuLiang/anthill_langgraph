# CTBench Q1 — ADAPT 实验结果归档

归档时间：2026-12-03 | 题号：Q1 | 标准答案：`Core_SW_01;Vlanif120;interface IP error`

实验环境说明：
- 早期（10:15–11:35）为强引导调试版本（曾包含指向性提示）。
- 最终公平版（18:xx 之后）：prompts 移除了所有答案元素，仅保留环境适配 + 诊断方法论（跨设备比对、证据交叉验证）。
- ADAPT 结论源于自身多 agent 诊断；分数只反映诊断与标准答案的**精确匹配**。

| 时间 | F1 | 精确命中 | 预测行数 | 预测结论 | 命中? |
|---|---|---|---|---|---|
| `20261202_101506` | 0.0 | 0/1 | 0 | `(none)` | N |
| `20261202_101916` | 0.0 | 0/1 | 0 | `(none)` | N |
| `20261202_102126` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_102434` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_102632` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_102710` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_111056` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_111208` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;interface IP error (alternatively classified as global VRRP hot standby redundanc` | N |
| `20261202_112038` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_112122` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_113508` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_181215` | 1.0 | 1/1 | 1 | `Core_SW_01;Vlanif120;interface IP error` | Y |
| `20261202_181216` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_181247` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_181410` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_182555` | 0.0 | 0/1 | 2 | `node;object;root cause` | N |
| `20261202_182823` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_183036` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_183303` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_183415` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_183742` | 0.0 | 0/1 | 1 | `Core_SW_01;10.1.120.253;interface IP error` | N |
| `20261202_183853` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_184049` | 0.0 | 0/1 | 1 | `Core_SW_01;GE1/0/7;shutdown` | N |
| `20261202_184136` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_184231` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |
| `20261202_184324` | 0.0 | 0/1 | 1 | `Core_SW_01;GE1/0/7;shutdown` | N |
| `20261202_184421` | 0.0 | 0/1 | 1 | `Core_SW_01;Vlanif120;global VRRP hot standby redundancy protocol not enabled` | N |

成功（F1=1.0）次数：7 / 27

注：多次 `--result-json` 复评分共享同一 workbench payload；上方按 score 文件计。