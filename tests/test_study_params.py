"""P4 时间参数的单一来源（2026-10-12）。

背景：``MINUTES_PER_PERIOD = 45`` / ``DEFAULT_HOURS_PER_DAY = 2.0`` 此前同时存在于
**两处** —— ``study_planner`` 的常量与 ``api/main.py`` 里硬编码的 ``45`` / ``2.0``。
改一处另一处不跟着变，是「同一件事两个来源」（与 D1「双实现并存」同一类病）。

现在收敛到 ``src/config.py`` 的 ``settings`` 一处，并开放环境变量校准。
本组锁三件事：

1. **同源**：``study_planner`` 的两个常量确实取自 ``settings``；
2. **默认值没被动过**：45 / 2.0 一变排程结果就变 —— 那必须是有意的调整，不是顺手；
3. **可校准**：``PERIOD_MINUTES`` / ``DEFAULT_HOURS_PER_DAY`` 能经环境变量覆盖。
"""

from __future__ import annotations

from src.config import Settings, settings
from src.personalization import study_planner


def test_study_params_come_from_settings_single_source():
    assert study_planner.MINUTES_PER_PERIOD == settings.period_minutes
    assert study_planner.DEFAULT_HOURS_PER_DAY == settings.default_hours_per_day


def test_defaults_are_unchanged():
    """默认值 = 排程结果的唯一变量。改它必须是有意的（并同步改文档）。"""
    assert settings.period_minutes == 45
    assert settings.default_hours_per_day == 2.0


def test_params_are_calibratable_via_env(monkeypatch):
    """真实作息只有本人知道 —— 所以必须能不改代码就校准。"""
    monkeypatch.setenv("PERIOD_MINUTES", "50")
    monkeypatch.setenv("DEFAULT_HOURS_PER_DAY", "3")
    s = Settings()
    assert s.period_minutes == 50
    assert s.default_hours_per_day == 3.0


def test_period_minutes_bounds_a_single_session():
    """单次学习时长不得超过一节 —— 这条约束不能因为换来源而失效。"""
    # 注意：模块级 study_planner 是**模块**，这里的 planner 才是实例 —— 别同名覆盖
    from src.personalization.study_planner import study_planner as planner

    plan = planner.plan(
        goal_id="ds_algo_final",
        mastery={},
        weeks_remaining=8,
        hours_per_day=settings.default_hours_per_day,
        session_minutes=999,          # 故意给个离谱的大值
    )
    # 必须被夹到「一节」以内（见 study_planner.plan 的 session_minutes 夹取）
    assert plan.budget.get("单次时长分钟") == study_planner.MINUTES_PER_PERIOD
