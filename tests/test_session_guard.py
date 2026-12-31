"""学习会话真实性判定的测试（2026-09-21，P4-6）。

盯住三件事：

1. **门槛由内容决定** —— 不同规模的知识点门槛必须不同（这就是涵尊要的
   「根据学习内容的不同设置不同的学习时长」）。一条恒为 0 或恒为定值的
   ``required_minutes`` 会让下面所有 ``too_short`` 用例失效，所以门槛分档
   本身就是断言。
2. **没到门槛不记账** —— 返回的 ``minutes`` 必须是 0，而不是「打折记一点」。
3. **三道闸都不静默** —— 截断要带 ``capped``，拒绝要带可读原因。
"""

from __future__ import annotations

import pytest

from src.personalization import session_guard as sg

# 图谱里的真实学时：0.5h（小）与 3.0h（大）—— 用它们验证分档有区分度
SMALL_HOURS = 0.5
LARGE_HOURS = 3.0


# ═══════════════════════════════════════
# 门槛分档
# ═══════════════════════════════════════


@pytest.mark.parametrize(
    "hours,expected_minutes,required_minutes",
    [
        (0.5, 30.0, 15.0),    # 小知识点：半小时的内容，学 15 分钟就算一次
        (1.0, 60.0, 30.0),
        (1.5, 90.0, 45.0),
        (2.0, 90.0, 45.0),    # 预期封顶 90 分钟（一次坐下来学不完 2 小时）
        (3.0, 90.0, 45.0),
    ],
)
def test_guard_tiers(hours, expected_minutes, required_minutes):
    g = sg.guard_for("n", "知识点", hours)
    assert g.expected_minutes == pytest.approx(expected_minutes)
    assert g.required_minutes == pytest.approx(required_minutes)


def test_threshold_differs_by_content():
    """**核心断言**：内容不同，门槛必须不同。

    如果哪天门槛退化成固定值，这一条会红 —— 那意味着小知识点会被过度
    要求（学 20 分钟够了却要 45），大知识点会被放过（学 5 分钟就记一次）。
    """
    small = sg.guard_for("a", "小", SMALL_HOURS)
    large = sg.guard_for("b", "大", LARGE_HOURS)
    assert small.required_minutes != large.required_minutes
    assert small.required_minutes == 15.0
    assert large.required_minutes == 45.0


def test_floor_never_below_absolute_minimum():
    """再小的知识点也有绝对地板 —— 否则「点一下就完成」就是合法的。"""
    g = sg.guard_for("tiny", "极小", 0.01)
    assert g.required_minutes >= sg.FLOOR_MINUTES


def test_missing_or_bad_hours_falls_back_and_says_so():
    """学时缺失/非法时兜底，但兜底值必须**写在返回值里**，不能装作图谱给的。"""
    for bad in (None, "", "abc", 0, -2):
        g = sg.guard_for("x", "未知", bad)  # type: ignore[arg-type]
        assert g.estimated_hours == 1.0
        assert "预计 1.0 小时" in g.to_dict()["basis"]


def test_daily_cap_and_span_cap_scale_with_content():
    small = sg.guard_for("a", "小", SMALL_HOURS)
    large = sg.guard_for("b", "大", LARGE_HOURS)
    assert small.daily_cap_minutes == pytest.approx(60.0)   # max(60, 30×2)
    assert large.daily_cap_minutes == pytest.approx(180.0)  # max(60, 90×2)
    assert small.span_cap_minutes == pytest.approx(90.0)    # 30×3
    assert large.span_cap_minutes == pytest.approx(270.0)   # 90×3


# ═══════════════════════════════════════
# 判定：没过门槛
# ═══════════════════════════════════════


def test_too_short_is_rejected_and_records_nothing():
    """点一下就想完成 —— 拒绝，且**不记 0.5 分钟**（记了就会稀释速度估计）。"""
    g = sg.guard_for("big", "大知识点", LARGE_HOURS)  # 门槛 45
    v = sg.evaluate(guard=g, elapsed_minutes=3.0)

    assert v.accepted is False
    assert v.level == "too_short"
    assert v.minutes == 0.0
    assert v.shortfall_minutes == pytest.approx(42.0)
    assert v.keep_pending is True, "要保留会话：学生接着学，到时长再点一次"
    assert "还差 42 分钟" in v.reason


def test_exactly_at_threshold_is_accepted():
    """边界：刚好到门槛就应当接受（门槛是下限，不是「大于」）。"""
    g = sg.guard_for("big", "大知识点", LARGE_HOURS)
    v = sg.evaluate(guard=g, elapsed_minutes=g.required_minutes)

    assert v.accepted is True
    assert v.minutes == pytest.approx(45.0)
    assert v.capped is False


def test_small_node_accepts_less_time_than_large_node():
    """同一段时长，小知识点算数、大知识点不算 —— 这就是「看内容是不同门槛」。"""
    small = sg.guard_for("s", "小", SMALL_HOURS)
    large = sg.guard_for("l", "大", LARGE_HOURS)

    assert sg.evaluate(guard=small, elapsed_minutes=20.0).accepted is True
    assert sg.evaluate(guard=large, elapsed_minutes=20.0).accepted is False


def test_zero_and_negative_elapsed_are_short():
    g = sg.guard_for("n", "点", SMALL_HOURS)
    for elapsed in (0.0, -5.0):
        assert sg.evaluate(guard=g, elapsed_minutes=elapsed).accepted is False


# ═══════════════════════════════════════
# 判定：三道闸
# ═══════════════════════════════════════


def test_overlong_span_is_capped_not_trusted():
    """晚上开始、第二天才点结束 —— 不能按 24 小时记账。

    这条同时钉住一个容易被忽略的关系：当前参数下**日上限恒比跨度上限更紧**，
    所以跨天会话最终记的是日上限。断言写成 ``min(两道闸)`` 而不是写死某个值 ——
    将来若放宽日上限，跨度闸接管，这条测试仍然正确。
    """
    g = sg.guard_for("n", "点", SMALL_HOURS)  # 跨度上限 90 分钟、日上限 60 分钟
    v = sg.evaluate(guard=g, elapsed_minutes=24 * 60)

    assert v.accepted is True
    assert v.capped is True
    assert v.minutes == pytest.approx(min(g.span_cap_minutes, g.daily_cap_minutes))
    assert v.elapsed_minutes == pytest.approx(24 * 60), "原始流逝要如实保留：截的是记账值，不是事实"


def test_span_cap_is_wider_than_daily_cap_by_design():
    """把上面那条关系本身变成断言 —— 免得哪天有人以为跨度闸在挡跨天挂机。"""
    for hours in (0.5, 1.0, 1.5, 3.0):
        g = sg.guard_for("n", "点", hours)
        assert g.span_cap_minutes >= g.daily_cap_minutes


def test_daily_cap_exhausted_is_rejected():
    """单日同节点记满 —— 拒绝，且**不保留会话**（今天再来也没意义）。"""
    g = sg.guard_for("n", "点", SMALL_HOURS)  # 日上限 60
    v = sg.evaluate(guard=g, elapsed_minutes=30.0, minutes_today=60.0)

    assert v.accepted is False
    assert v.level == "daily_cap"
    assert v.minutes == 0.0
    assert v.keep_pending is False
    assert "已记满" in v.reason


def test_daily_cap_partially_remaining_is_truncated():
    """剩 10 分钟额度就只记 10 分钟 —— 截断而非整条丢弃（学生的投入不被抹掉）。"""
    g = sg.guard_for("n", "点", SMALL_HOURS)  # 日上限 60
    v = sg.evaluate(guard=g, elapsed_minutes=50.0, minutes_today=50.0)

    assert v.accepted is True
    assert v.capped is True
    assert v.minutes == pytest.approx(10.0)


def test_cooldown_remaining():
    assert sg.cooldown_remaining(None) == 0.0
    assert sg.cooldown_remaining(10.0) == 0.0
    assert sg.cooldown_remaining(2.0) == pytest.approx(1.0)
    assert sg.cooldown_remaining(0.0) == pytest.approx(sg.COOLDOWN_MINUTES)


# ═══════════════════════════════════════
# 折成掌握度得分：不能冒充测评
# ═══════════════════════════════════════


def test_completion_score_never_claims_full_mastery():
    """时长只说明「投入」。坐够时间的得分必须**低于**一次测评满分。"""
    g = sg.guard_for("n", "点", LARGE_HOURS)
    full = sg.completion_score(minutes=g.expected_minutes, guard=g)
    just_enough = sg.completion_score(minutes=g.required_minutes, guard=g)

    assert full == pytest.approx(0.7)
    assert just_enough == pytest.approx(0.6)
    assert full < 1.0
    assert full <= 0.7, "「学过一遍」不该冒充「考过一遍」"
