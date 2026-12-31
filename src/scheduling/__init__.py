"""课表排程域 —— 时间建模与（后续）约束排程求解。

归属说明（2026-09-15 P2 课表桥接）：节次解析、学期规范化、时间栅格这些规则
**统一在这里实现一次**，课表侧的 Agent Bridge 只搬原始数据。理由是踩过的坑——
``syh_course.time_slot`` 是自由文本 ``"1-2节"``、``semester`` 出现过 ``2026-2027-3``
这类取值，若不先规范化，脏数据会直接让排程崩掉。
"""

from .slots import (
    MAX_PERIODS_PER_DAY,
    CourseOccupancy,
    TimeGrid,
    TimeSlot,
    is_valid_semester,
    normalize_semester,
    parse_periods,
    parse_time_slot,
)

__all__ = [
    "MAX_PERIODS_PER_DAY",
    "CourseOccupancy",
    "TimeGrid",
    "TimeSlot",
    "is_valid_semester",
    "normalize_semester",
    "parse_periods",
    "parse_time_slot",
]
