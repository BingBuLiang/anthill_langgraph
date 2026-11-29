# CTBench 第 1 题数据与回放

本目录包含第 1 题的 47 台设备、910 份 UTF-8 回显以及静态 HTTP 服务器。运行环境、冒烟命令、当前 anthill 诊断入口和实验结果见 [CTBench 回放与诊断实验](../CTbench.md)。

| 路径 | 用途 |
| --- | --- |
| `1/<设备名>/*.txt` | 预采集的 CLI 文本 |
| `q1_full_question_information.json` | 题干及独立评测标注 |
| `server_clean_c.py` | 原始 Flask 回放实现 |
| `requirements.txt` | 回放服务器依赖 |
| `../scripts/run_ctbench_server.py` | 将本目录作为数据根加载的启动器 |
| `../scripts/run_ctbench.py` | 无模型探针与当前 Case Runtime 的 Q1 真实模型入口 |

## 原始 HTTP API

- `GET /ip/health` 检查服务。
- `POST /ip/api/agent/get_devices_list` 使用 `{"question_id":1}` 获取清单。
- `POST /ip/api/agent/execute` 使用 `{"question_number":1,"device_name":"Core_SW_01","command":"display ip interface brief"}` 获取回显。

题号字段名因接口而异。命令不匹配或缺少回显可能产生 HTTP 422。该状态不证明真实设备上缺少对应资源。

当前诊断接入只开放 Q1 所需的受限回放命令。探针中的 `display current-configuration interface Vlanif120` 由适配器从完整配置捕获中提取已审查的接口地址和 VRRP 行。原始 HTTP API 仍按服务器自身合同提供静态回放。
