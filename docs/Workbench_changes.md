# Workbench 变更索引

## 2026-12-12 原文首交与验证交接

以下变更以 3c924b0 为基线。

- **DELETE**　[evidence_access.py](../src/anthill/case/evidence_access.py) 去掉 Case 默认 128 KiB 的累计首交上限。保留按主体和区间的首交计量，未设上限时线上余额为 JSON null。
- **REPLACE**　[verification_runner.py](../src/anthill/case/orchestration/verification_runner.py) 区分未设上限与余额为零。HVA 提交 REPORT 后，除本委派新采集的观测外，还把报告来源中本主体实际收到的有效 stdout 区间交给已有待交付队列。来源定位由 EvidenceAccess 按当前权限复核。GDA 依旧独立取得原文，未复制 HVA 的引用资格。
- **修正恢复**　[epistemic_recovery.py](../src/anthill/case/epistemic_recovery.py) 区分失败的交互记录与实际证据。仅通信来源可核对没有输出流、没有 Evidence 的失败执行记录。用同库原权限和撤权对照检查。
- **RETAIN**　[turn_admission.py](../src/anthill/case/orchestration/turn_admission.py) 的接收方权限、归档摘要、已读覆盖和发送确认，原有容量控制、显式预算、报告适用性、独立验证与 [decision_admission.py](../src/anthill/case/orchestration/decision_admission.py) 结案校验保持不变。
- **回放**　[run_p3_stabilization_replay.py](../scripts/run_p3_stabilization_replay.py) 为中断归档从 SQLite 读取唯一 Case，按对应观测重绑 raw-cli 引用，支持显式选择录制序号。[replay_workbench_handoffs.py](../scripts/replay_workbench_handoffs.py) 运行三份录制及隔离对照。[audit_workbench_handoffs.py](../scripts/audit_workbench_handoffs.py) 核对请求、交付、拒绝与恢复结果。实验对象与纠正动作仅在离线脚本出现。
- **测试**　[test_evidence_access.py](../tests/unit/test_evidence_access.py) 覆盖未设上限的余额、超过八个有效区间、未确认窗口、来源失权及接收方权限。[test_scp_default_retain.py](../tests/integration/test_scp_default_retain.py) 复现 GDA 仅有尾段、HVA 恢复全文却只引用尾段的情形。[test_r2_scoping_resource_allocation.py](../tests/integration/test_r2_scoping_resource_allocation.py) 核对默认 Case 余额和 Scoping 独立局部上限。

## 前一阶段变更

统计基于交付前工作树与 1a2518e 的逐文件差异，新增文件按实际行数计。共享工作树中部分文件也包含同期准入、时效及配置锚点修改，数字是文件差异，不能全部归因于 Workbench。包含共享文件的未提交差异。

| 文件 | 增 | 删 |
|---|---:|---:|
| [docs/.gitignore](../docs/.gitignore) | 3 | 1 |
| [scripts/audit_workbench_replay.py](../scripts/audit_workbench_replay.py) | 359 | 0 |
| [scripts/ctbench_p1.py](../scripts/ctbench_p1.py) | 2 | 2 |
| [scripts/ctbench_p2_inputs.py](../scripts/ctbench_p2_inputs.py) | 4 | 4 |
| [scripts/run_causal_e3_c1_h.py](../scripts/run_causal_e3_c1_h.py) | 5 | 4 |
| [scripts/run_causal_e3_c2_p1.py](../scripts/run_causal_e3_c2_p1.py) | 5 | 4 |
| [scripts/run_p0_evidence_experiment.py](../scripts/run_p0_evidence_experiment.py) | 4 | 3 |
| [scripts/run_p2_cognitive_acceptance.py](../scripts/run_p2_cognitive_acceptance.py) | 26 | 13 |
| [scripts/run_p3_s5_verification.py](../scripts/run_p3_s5_verification.py) | 4 | 3 |
| [scripts/run_p3_stabilization_replay.py](../scripts/run_p3_stabilization_replay.py) | 10 | 3 |
| [scripts/run_r2_closure_decisions.py](../scripts/run_r2_closure_decisions.py) | 2 | 1 |
| [src/anthill/case/evidence_access.py](../src/anthill/case/evidence_access.py) | 27 | 75 |
| [src/anthill/case/orchestration/dynamic_scoping.py](../src/anthill/case/orchestration/dynamic_scoping.py) | 4 | 4 |
| [src/anthill/case/orchestration/scoping_runner.py](../src/anthill/case/orchestration/scoping_runner.py) | 7 | 5 |
| [src/anthill/case/orchestration/turn_admission.py](../src/anthill/case/orchestration/turn_admission.py) | 2 | 2 |
| [src/anthill/case/orchestration/verification_host.py](../src/anthill/case/orchestration/verification_host.py) | 2 | 4 |
| [src/anthill/case/orchestration/verification_runner.py](../src/anthill/case/orchestration/verification_runner.py) | 27 | 6 |
| [src/anthill/contracts/evidence_access.py](../src/anthill/contracts/evidence_access.py) | 1 | 1 |
| [src/anthill/ctbench/sdk_audit.py](../src/anthill/ctbench/sdk_audit.py) | 1 | 1 |
| [src/anthill/diagnosis/agents/definitions/diagnosis.md](../src/anthill/diagnosis/agents/definitions/diagnosis.md) | 3 | 1 |
| [src/anthill/diagnosis/agents/definitions/scoping.md](../src/anthill/diagnosis/agents/definitions/scoping.md) | 3 | 1 |
| [src/anthill/diagnosis/agents/definitions/verifier.md](../src/anthill/diagnosis/agents/definitions/verifier.md) | 4 | 2 |
| [src/anthill/diagnosis/agents/native_tools.py](../src/anthill/diagnosis/agents/native_tools.py) | 15 | 20 |
| [src/anthill/diagnosis/agents/structured.py](../src/anthill/diagnosis/agents/structured.py) | 28 | 4 |
| [src/anthill/diagnosis/agents/workbench.py](../src/anthill/diagnosis/agents/workbench.py) | 229 | 0 |
| [src/anthill/diagnosis/general_diagnosis/supervisor.py](../src/anthill/diagnosis/general_diagnosis/supervisor.py) | 22 | 3 |
| [src/anthill/diagnosis/hypothesis_verification/planner.py](../src/anthill/diagnosis/hypothesis_verification/planner.py) | 4 | 15 |
| [src/anthill/infrastructure/agent_backends/model_debug.py](../src/anthill/infrastructure/agent_backends/model_debug.py) | 2 | 2 |
| [src/anthill/infrastructure/agent_backends/structured_openai.py](../src/anthill/infrastructure/agent_backends/structured_openai.py) | 11 | 8 |
| [tests/c5_sdk_capture.py](../tests/c5_sdk_capture.py) | 5 | 4 |
| [tests/diagnosis/general_diagnosis/test_supervisor_config_compaction.py](../tests/diagnosis/general_diagnosis/test_supervisor_config_compaction.py) | 3 | 2 |
| [tests/diagnosis/scoping/test_native_controlled.py](../tests/diagnosis/scoping/test_native_controlled.py) | 12 | 8 |
| [tests/integration/conftest.py](../tests/integration/conftest.py) | 33 | 0 |
| [tests/integration/gda_fixtures.py](../tests/integration/gda_fixtures.py) | 2 | 1 |
| [tests/integration/run_scoping_experiment.py](../tests/integration/run_scoping_experiment.py) | 2 | 1 |
| [tests/integration/test_c07_authority_boundary.py](../tests/integration/test_c07_authority_boundary.py) | 6 | 5 |
| [tests/integration/test_c07_independent_review.py](../tests/integration/test_c07_independent_review.py) | 6 | 5 |
| [tests/integration/test_c1_directed_protocol.py](../tests/integration/test_c1_directed_protocol.py) | 3 | 2 |
| [tests/integration/test_c3_report_authority.py](../tests/integration/test_c3_report_authority.py) | 24 | 23 |
| [tests/integration/test_ca_a_return_only_projection.py](../tests/integration/test_ca_a_return_only_projection.py) | 7 | 4 |
| [tests/integration/test_ca_a_skill_delivery_progress.py](../tests/integration/test_ca_a_skill_delivery_progress.py) | 6 | 5 |
| [tests/integration/test_ca_a_structural_discovery.py](../tests/integration/test_ca_a_structural_discovery.py) | 8 | 7 |
| [tests/integration/test_ca_a_vrp_extraction_integration.py](../tests/integration/test_ca_a_vrp_extraction_integration.py) | 4 | 3 |
| [tests/integration/test_causal_reasoning_c1_h_egress.py](../tests/integration/test_causal_reasoning_c1_h_egress.py) | 21 | 10 |
| [tests/integration/test_causal_reasoning_c1_h_offline.py](../tests/integration/test_causal_reasoning_c1_h_offline.py) | 5 | 4 |
| [tests/integration/test_causal_reasoning_c2_p0.py](../tests/integration/test_causal_reasoning_c2_p0.py) | 13 | 16 |
| [tests/integration/test_configuration_anchor_authority.py](../tests/integration/test_configuration_anchor_authority.py) | 4 | 4 |
| [tests/integration/test_configuration_fault_anchor.py](../tests/integration/test_configuration_fault_anchor.py) | 1 | 1 |
| [tests/integration/test_ctbench_runner.py](../tests/integration/test_ctbench_runner.py) | 3 | 2 |
| [tests/integration/test_diagnose_entry.py](../tests/integration/test_diagnose_entry.py) | 12 | 19 |
| [tests/integration/test_hva_verification_update.py](../tests/integration/test_hva_verification_update.py) | 8 | 7 |
| [tests/integration/test_hypothesis_read_references.py](../tests/integration/test_hypothesis_read_references.py) | 3 | 2 |
| [tests/integration/test_initial_handoff_authority.py](../tests/integration/test_initial_handoff_authority.py) | 9 | 8 |
| [tests/integration/test_initial_scoping_handoff.py](../tests/integration/test_initial_scoping_handoff.py) | 7 | 6 |
| [tests/integration/test_interaction_c0_native_wire.py](../tests/integration/test_interaction_c0_native_wire.py) | 20 | 16 |
| [tests/integration/test_k5_a_r_handoff.py](../tests/integration/test_k5_a_r_handoff.py) | 9 | 5 |
| [tests/integration/test_k5_b_s2_property_alignment.py](../tests/integration/test_k5_b_s2_property_alignment.py) | 3 | 2 |
| [tests/integration/test_k5_b_vrrp_locator.py](../tests/integration/test_k5_b_vrrp_locator.py) | 3 | 2 |
| [tests/integration/test_p0b_scoping_handoff.py](../tests/integration/test_p0b_scoping_handoff.py) | 3 | 2 |
| [tests/integration/test_p1_evidence_delivery_integrity.py](../tests/integration/test_p1_evidence_delivery_integrity.py) | 11 | 10 |
| [tests/integration/test_p22_epistemic_boundaries.py](../tests/integration/test_p22_epistemic_boundaries.py) | 4 | 3 |
| [tests/integration/test_p27_c2_disclosure.py](../tests/integration/test_p27_c2_disclosure.py) | 3 | 2 |
| [tests/integration/test_p2_cognitive_acceptance.py](../tests/integration/test_p2_cognitive_acceptance.py) | 1 | 1 |
| [tests/integration/test_p2_material_visibility.py](../tests/integration/test_p2_material_visibility.py) | 45 | 52 |
| [tests/integration/test_p2_resource_execution_closure.py](../tests/integration/test_p2_resource_execution_closure.py) | 8 | 7 |
| [tests/integration/test_p30_nested_resource_budget.py](../tests/integration/test_p30_nested_resource_budget.py) | 1 | 1 |
| [tests/integration/test_p30_resource_crossing.py](../tests/integration/test_p30_resource_crossing.py) | 1 | 1 |
| [tests/integration/test_p3_diagnostic_response.py](../tests/integration/test_p3_diagnostic_response.py) | 9 | 8 |
| [tests/integration/test_p3_s5_verification.py](../tests/integration/test_p3_s5_verification.py) | 6 | 5 |
| [tests/integration/test_p3_s6_cognitive_integrity.py](../tests/integration/test_p3_s6_cognitive_integrity.py) | 5 | 4 |
| [tests/integration/test_p4_a_1_vertical_slices.py](../tests/integration/test_p4_a_1_vertical_slices.py) | 4 | 3 |
| [tests/integration/test_p4_a_5_epistemic_recovery.py](../tests/integration/test_p4_a_5_epistemic_recovery.py) | 12 | 11 |
| [tests/integration/test_p4_e3_vrp_topology.py](../tests/integration/test_p4_e3_vrp_topology.py) | 6 | 5 |
| [tests/integration/test_p4_e4_knowledge_handoff.py](../tests/integration/test_p4_e4_knowledge_handoff.py) | 11 | 7 |
| [tests/integration/test_pilot_a_contract_remediation.py](../tests/integration/test_pilot_a_contract_remediation.py) | 3 | 2 |
| [tests/integration/test_r1_cross_scope_authorization.py](../tests/integration/test_r1_cross_scope_authorization.py) | 6 | 5 |
| [tests/integration/test_r1_hybrid_topology_construction.py](../tests/integration/test_r1_hybrid_topology_construction.py) | 9 | 8 |
| [tests/integration/test_r1_multihop_integration.py](../tests/integration/test_r1_multihop_integration.py) | 14 | 7 |
| [tests/integration/test_r1_topology_extraction.py](../tests/integration/test_r1_topology_extraction.py) | 1 | 1 |
| [tests/integration/test_r2_closure_archive.py](../tests/integration/test_r2_closure_archive.py) | 43 | 16 |
| [tests/integration/test_r2_closure_replanning.py](../tests/integration/test_r2_closure_replanning.py) | 3 | 3 |
| [tests/integration/test_r2_closure_verification_calibration.py](../tests/integration/test_r2_closure_verification_calibration.py) | 2 | 2 |
| [tests/integration/test_r2_evidence_retrieval.py](../tests/integration/test_r2_evidence_retrieval.py) | 4 | 3 |
| [tests/integration/test_r2_graceful_settlement.py](../tests/integration/test_r2_graceful_settlement.py) | 5 | 21 |
| [tests/integration/test_r2_incremental_hypothesis.py](../tests/integration/test_r2_incremental_hypothesis.py) | 3 | 3 |
| [tests/integration/test_r2_q37_robustness.py](../tests/integration/test_r2_q37_robustness.py) | 3 | 2 |
| [tests/integration/test_r2_scoping_resource_allocation.py](../tests/integration/test_r2_scoping_resource_allocation.py) | 9 | 7 |
| [tests/integration/test_rca_hva_admission.py](../tests/integration/test_rca_hva_admission.py) | 40 | 9 |
| [tests/integration/test_realignment_p2_hva_faults.py](../tests/integration/test_realignment_p2_hva_faults.py) | 2 | 1 |
| [tests/integration/test_realignment_p2_native_history.py](../tests/integration/test_realignment_p2_native_history.py) | 7 | 6 |
| [tests/integration/test_realignment_p3_recall.py](../tests/integration/test_realignment_p3_recall.py) | 12 | 11 |
| [tests/integration/test_realignment_p3_search_locators.py](../tests/integration/test_realignment_p3_search_locators.py) | 7 | 6 |
| [tests/integration/test_realignment_p4a_assignment.py](../tests/integration/test_realignment_p4a_assignment.py) | 13 | 13 |
| [tests/integration/test_realignment_p4a_pending_report.py](../tests/integration/test_realignment_p4a_pending_report.py) | 8 | 7 |
| [tests/integration/test_realignment_p4b_execution.py](../tests/integration/test_realignment_p4b_execution.py) | 8 | 7 |
| [tests/integration/test_runtime_p01.py](../tests/integration/test_runtime_p01.py) | 16 | 15 |
| [tests/integration/test_runtime_p06.py](../tests/integration/test_runtime_p06.py) | 6 | 5 |
| [tests/integration/test_runtime_p2a.py](../tests/integration/test_runtime_p2a.py) | 3 | 2 |
| [tests/integration/test_scoping_capability_p2.py](../tests/integration/test_scoping_capability_p2.py) | 14 | 9 |
| [tests/integration/test_scoping_topology_update.py](../tests/integration/test_scoping_topology_update.py) | 14 | 12 |
| [tests/integration/test_scp_default_retain.py](../tests/integration/test_scp_default_retain.py) | 25 | 13 |
| [tests/integration/test_structural_assertions_k4.py](../tests/integration/test_structural_assertions_k4.py) | 6 | 5 |
| [tests/integration/test_unified_topology_acceptance.py](../tests/integration/test_unified_topology_acceptance.py) | 8 | 7 |
| [tests/integration/test_verify_open_controlled.py](../tests/integration/test_verify_open_controlled.py) | 4 | 3 |
| [tests/native_tool_fixture.py](../tests/native_tool_fixture.py) | 3 | 2 |
| [tests/unit/test_evidence_access.py](../tests/unit/test_evidence_access.py) | 47 | 26 |
| [tests/unit/test_sdk_workbench.py](../tests/unit/test_sdk_workbench.py) | 137 | 0 |

## 真实 Q37 追加验收

新增 [audit_workbench_live.py](../scripts/audit_workbench_live.py)（355 行）只读核对生产 SDK、账本与 SQLite 事件。[复盘](Workbench_Q37_offline.md) 和 [逐轮数据](Workbench_Q37_live.json) 覆盖三次独立付费运行。
