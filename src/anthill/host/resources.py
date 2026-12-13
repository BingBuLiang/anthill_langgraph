from enum import StrEnum


class BudgetResource(StrEnum):
    """资源预算维度。"""

    EVIDENCE_ACCESS = "EVIDENCE_ACCESS"
    ARCHIVE_SCAN_BYTES = "ARCHIVE_SCAN_BYTES"
    MODEL_RAW_BYTES = "MODEL_RAW_BYTES"
    """成功恢复的新增原文字节，按实例、观测、流、摘要和区间去重。"""

    NETWORK_READ = "NETWORK_READ"
    """对网络设备的采集或读取操作次数（网络 I/O 成本）。"""

    LLM_CALL = "LLM_CALL"
    """对大型语言模型（LLM）的单次请求调用次数。"""

    LLM_TOKEN = "LLM_TOKEN"
    """语言模型调用的 Token 消耗量。"""

    SCOPE_PIVOT = "SCOPE_PIVOT"
    """调查范围修订次数。"""
