---
skill_id: vendor.huawei.hrp-state.ref
version: 1.0.0
kind: vendor
summary: Firewall heartbeat alarm and active/standby status on the V600R020C00 baseline.
applicability:
  vendor: huawei
  os_family: huawei-vrp-ctbench
  os_versions:
    - V600R020C00
---

# HRP heartbeat and local state

Huawei Qiankun [FW alarms from V600R020C00, ALM-15795049](https://support.huaweicloud.com/moredocuments-qiankuncs/alarm_detail_100000_15795049.html),
parameters, causes and handling for cause 3, documents `display hrp state`.
The section is restricted to the named FW baseline. This read shows
active/standby state and fault and robustness indicators. A single side's
report cannot establish the peer's simultaneous belief or a session copy.

The alarm identifies a heartbeat change and the two participants. Link
interruption, an unavailable peer, administrative state and a chassis
controller switchover can produce similar symptoms. Interface history and
peer event times distinguish them. The alarm gives no per-flow loss count.
Knowledge gaps include per-model coefficient calculations, session classes
and CLI availability on earlier builds.
