"""bias_check（偏科检测 / 节奏检查）纯函数的契约锁。

守的是 2026-10-25 修复的契约：工作台按钮走**本地统计**（e2e B4/B5），
不碰 AnalyticsAgent 的超星数据路径。
"""

from __future__ import annotations

import pytest

from src.personalization.bias_check import bias_stats, pace_stats


# ═══════════════════════════════════════
# 偏科
# ═══════════════════════════════════════

def test_bias_basic_fields():
    r = bias_stats({"数据结构": 92, "计算机组成": 58, "操作系统": 85})
    assert r["overall_avg"] == 78.33
    assert r["score_std"] == 14.66          # 总体标准差（无 Bessel 修正）
    assert r["bias_threshold"] == 15.0
    assert r["subjects"] == ["数据结构", "计算机组成", "操作系统"]
    assert r["biased_subjects"] == ["计算机组成"]   # 弱科口径：低于均分超阈值


def test_bias_no_bias_when_balanced():
    r = bias_stats({"A": 80, "B": 82})
    assert r["biased_subjects"] == []


def test_bias_accepts_score_objects():
    """前端 parseScores 会把数字转成 {score}，两种形态都要收。"""
    r = bias_stats({"A": {"score": 90}, "B": {"score": 70}})
    assert r["overall_avg"] == 80.0


@pytest.mark.parametrize("bad", [
    {},                      # 空
    {"A": "高"},             # 非数字
    {"A": None},
    {"A": {"no_score": 1}},  # 对象缺 score
])
def test_bias_rejects_bad_input(bad):
    """B5：非法输入给可读错误，不静默按 0 统计。"""
    with pytest.raises(ValueError):
        bias_stats(bad)


# ═══════════════════════════════════════
# 节奏
# ═══════════════════════════════════════

SCHEDULE = [
    {"week": 1, "topic": "绪论", "points": ["intro_ds"]},
    {"week": 2, "topic": "线性表", "points": ["linear_list"]},
    {"week": 3, "topic": "栈与队列", "points": ["stack"]},
]


def test_pace_on_track():
    r = pace_stats(SCHEDULE, course_week=3, mastery={"intro_ds": 0.9, "linear_list": 0.8, "stack": 0.7})
    assert r["student_effective_week"] == 3
    assert r["gap_weeks"] == 0 and r["urgency_level"] == "on_track"
    assert r["catch_up_plan"] == []


def test_pace_lagging_by_mastery():
    r = pace_stats(SCHEDULE, course_week=3, mastery={"intro_ds": 0.9, "linear_list": 0.3, "stack": 0.0})
    assert r["student_effective_week"] == 1
    assert r["gap_weeks"] == 2 and r["urgency_level"] == "urgent"
    assert r["catch_up_plan"] == ["线性表", "栈与队列"]


def test_pace_by_activity_fallback():
    """无 mastery 数据时按作业完成率折算（1/3 完成 × 3 周 → 有效进度 1 周）。"""
    r = pace_stats(SCHEDULE, course_week=3, mastery={}, activity={"completed_assignments": 1, "total_assignments": 3})
    assert r["student_effective_week"] == 1
    assert r["gap_weeks"] == 2
    assert r["catch_up_plan"] == ["线性表", "栈与队列"]


def test_pace_rejects_bad_course_week():
    with pytest.raises(ValueError):
        pace_stats(SCHEDULE, course_week=9)
    with pytest.raises(ValueError):
        pace_stats([], course_week=1)
