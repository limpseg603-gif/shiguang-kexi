"""学情分析的**本地确定性**统计 —— 偏科检测与节奏检查。

## 为什么独立成模块（2026-10-25 修复）

``/workspace`` 的两个按钮走的是**学生手输数据 + 本地统计**（e2e B4/B5 锁定的契约，
"零大模型额度消耗"）；而 ``AnalyticsAgent.analyze_subject_bias`` 走的是
**超星作业统计**（需要 course_id 与连接器数据）。恢复时路由被接到了后者，
导致工作台按钮 400 —— 两个语义并存但入口不同，不是同一个功能的两个名字。

## 口径（显式声明，不是从旧版猜的）

* 偏科：``overall_avg`` 为算术平均；``score_std`` 为**总体**标准差
  （样本即全部输入科目，不做 Bessel 修正）；科目分**低于均分超过**
  ``bias_threshold``（默认 15 分）记为偏科 —— 弱科口径；
* 节奏：``student_effective_week`` = 从第 1 周起**连续**掌握达标（知识点平均
  mastery ≥ 0.6）的最后一周；无 mastery 数据时按作业完成率折算
  ``course_week × completed/total``。gap = 课程进度 − 学生有效进度；
  gap ≤ 0 → ``on_track``，≤ 1 → ``watch``，否则 ``urgent``。

所有字段无值时**如实省略或报错**，不编造 0 值（B5 的原始要求）。
"""

from __future__ import annotations

import math
from typing import Any

DEFAULT_BIAS_THRESHOLD = 15.0
MASTERY_PASS = 0.6


def bias_stats(scores: dict[str, Any], bias_threshold: float = DEFAULT_BIAS_THRESHOLD) -> dict[str, Any]:
    """多学科成绩偏科检测（纯本地）。

    Args:
        scores: ``{科目: 数字}`` 或 ``{科目: {"score": 数字, ...}}``
        bias_threshold: 偏科阈值（分）
    """
    if not isinstance(scores, dict) or not scores:
        raise ValueError("scores 应为 { 科目: 分数 } 形式的非空对象")

    values: dict[str, float] = {}
    for name, raw in scores.items():
        if isinstance(raw, dict):
            raw = raw.get("score")
        if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(raw):
            raise ValueError(f"科目「{name}」应为数字，或含 score 字段的对象")
        values[str(name)] = float(raw)

    n = len(values)
    avg = sum(values.values()) / n
    std = math.sqrt(sum((v - avg) ** 2 for v in values.values()) / n)
    weak = sorted(name for name, v in values.items() if avg - v > bias_threshold)

    return {
        "overall_avg": round(avg, 2),
        "score_std": round(std, 2),
        "bias_threshold": bias_threshold,
        "biased_subjects": weak,
        "subjects": list(values.keys()),
    }


def pace_stats(
    schedule: list[dict[str, Any]],
    course_week: int,
    mastery: dict[str, float] | None = None,
    activity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """课程进度 vs 学生有效进度（B4 口径：输出节奏字段，不混入偏科模板）。"""
    if not isinstance(schedule, list) or not schedule:
        raise ValueError("schedule 应为 [{week, topic, points}] 形式的非空数组")
    if not isinstance(course_week, int) or not 1 <= course_week <= len(schedule):
        raise ValueError(f"course_week 应在 1..{len(schedule)}")

    mastery = mastery or {}
    activity = activity or {}

    # ── 学生有效进度 ──
    student_effective_week = 0
    if mastery:
        for item in schedule[:course_week]:
            points = [p for p in (item.get("points") or []) if p in mastery]
            if not points:
                break  # 无掌握数据的周不能默认算通过 —— 连续性中断
            ok = sum(mastery[p] for p in points) / len(points) >= MASTERY_PASS
            if ok:
                student_effective_week = int(item.get("week") or 0)
            else:
                break
    else:
        completed = activity.get("completed_assignments")
        total = activity.get("total_assignments")
        if isinstance(completed, (int, float)) and isinstance(total, (int, float)) and total > 0:
            student_effective_week = round(course_week * min(completed / total, 1.0))

    gap = course_week - student_effective_week
    if gap <= 0:
        level, message = "on_track", "节奏正常：学生有效进度已跟上课程进度。"
    elif gap == 1:
        level, message = "watch", f"轻度落后：学生有效进度比课程慢 {gap} 周。"
    else:
        level, message = "urgent", f"明显落后：学生有效进度比课程慢 {gap} 周。"

    catch_up = [
        str(item.get("topic") or f"第 {item.get('week')} 周")
        for item in schedule[student_effective_week:course_week]
    ]

    return {
        "course_week": course_week,
        "student_effective_week": student_effective_week,
        "gap_weeks": gap,
        "urgency_level": level,
        "message": message,
        "catch_up_plan": catch_up,
    }
