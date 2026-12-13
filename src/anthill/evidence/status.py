from enum import StrEnum


class ObservationStatus(StrEnum):
    """工具执行状态，与证据可用性分开记录。"""

    SUCCEEDED = "SUCCEEDED"
    """工具执行成功，正常产出采集输出。"""

    FAILED = "FAILED"
    """工具执行失败（发生系统、通信或运行时异常）。"""

    TIMED_OUT = "TIMED_OUT"
    """工具执行超时（超时属于工具执行异常，绝不代表“没有路由”）。"""

    PERMISSION_DENIED = "PERMISSION_DENIED"
    """权限不足或鉴权被拒（未授权绝不代表目标对象不存在）。"""

    UNSUPPORTED = "UNSUPPORTED"
    """目标设备或环境不支持该采集能力。"""


class EvidenceReadStatus(StrEnum):
    """面向目标的取证结果状态。"""

    ACQUIRED = "ACQUIRED"
    """证据已完整获取，能充分满足该目标的取证要求。"""

    INCOMPLETE = "INCOMPLETE"
    """证据读取不完整（工具成功也可能 INCOMPLETE，如发生截断或信息缺失）。"""

    BLOCKED = "BLOCKED"
    """取证动作被依赖条件、门禁或策略阻断。"""

    UNSUPPORTED = "UNSUPPORTED"
    """当前目标或协议不支持所需取证项。"""

    UNKNOWN = "UNKNOWN"
    """取证结果状态未知。"""

    ERROR = "ERROR"
    """取证过程解析或处理发生错误。"""


class CoverageCompleteness(StrEnum):
    """对象域或查询的覆盖完整度。"""

    COMPLETE = "COMPLETE"
    """完全覆盖（指定范围内所有相关对象均已完整扫描/采集）。"""

    PARTIAL = "PARTIAL"
    """部分覆盖（局部结果可作为正向见证，负向推导要求闭域完全覆盖）。"""

    UNKNOWN = "UNKNOWN"
    """覆盖完整度未知。"""


class NegativeProofStatus(StrEnum):
    """否定推导能力状态。"""

    CLOSED_WORLD = "CLOSED_WORLD"
    """闭域假定生效（在该域内“未观察到”即可严格推导为“不存在”）。"""

    OPEN_WORLD = "OPEN_WORLD"
    """开域假定（信息不完全，“未观察到”绝不能直接推导为“不存在”）。"""

    UNKNOWN = "UNKNOWN"
    """否定推导上下文或语义未知（完整度和闭域语义不是一个字段）。"""


class EvidenceOrigin(StrEnum):
    """证据属性值的数据来源途径。"""

    EXPLICIT_CONFIG = "EXPLICIT_CONFIG"
    """来自设备或系统的显式配置（如 running-config 明文声明）。"""

    OBSERVED_STATE = "OBSERVED_STATE"
    """来自设备运行时动态观测到的状态（如 RIB/FIB 表项、动态会话）。"""

    DEFAULT_DERIVED = "DEFAULT_DERIVED"
    """基于协议规范推导的默认值（默认推导绝不能当成显式配置）"""


class TargetTimeSemantics(StrEnum):
    """证据适用性要求的目标时间语义。"""

    CURRENT = "CURRENT"
    AT_INSTANT = "AT_INSTANT"
    WITHIN_WINDOW = "WITHIN_WINDOW"
    HOLDS_THROUGHOUT = "HOLDS_THROUGHOUT"
    COEXISTENT = "COEXISTENT"
