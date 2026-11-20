"""anthill 入口层：CLI、外部输入适配与依赖装配（Composition Root）。

本包只做三件事：

- `input`：把外部 JSON 校验成入口模型（Scenario / Verification Plan）；
- `bootstrap`：把 `.env`、实验接入配置、Case Application 装配起来；
- `cli`：解析命令行、调用 `DiagnosisApplication.start()`、打印结果或错误。

设备授权、Claim 真值、证据账本与结案判定都不在这里，它们在
`anthill.case`、`anthill.evidence`、`anthill.verification` 中。
"""
