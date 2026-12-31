"""事前预警测试（2026-09-21，P4-6 / 亮点二）。

盯住四件事：

1. **速度来源的优先级链**（涵尊 2026-09-21 定）：会话记录 → 复习行为 → 自填 → 说没有。
   每一级都必须**如实标注来源与置信度** —— 「按当前速度」里的"速度"到底是什么，
   直接决定这个预测可不可信。
2. **不猜**：三级都没有速度数据时返回 ``insufficient_data``，绝不编一个速度充数。
3. **可追溯**：``trace`` 里每一项都要带来源（亮点二的验证要求）。
4. **不重算**：知识缺口学时必须来自 ``study_planner`` 的预算 —— 本项目已定下
   「一份算法只有一处实现」，重算必然与计划漂移。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from src.personalization import risk_forecast as rf
from src.personalization import study_session as ss

NOW = datetime(2026, 9, 21, 10, 0, 0)


def stamps(days_ago: list[float]) -> list[str]:
    return [(NOW - timedelta(days=d)).isoformat() for d in days_ago]


# ═══════════════════════════════════════
# 速度来源：优先级与标注
# ═══════════════════════════════════════


def test_sessions_win_over_reviews_and_self_report():
    est = rf.estimate_speed(
        sessions=[
            {"at": (NOW - timedelta(days=1)).isoformat(), "minutes": 120},
            {"at": (NOW - timedelta(days=2)).isoformat(), "minutes": 60},
        ],
        review_timestamps=stamps([1, 2, 3]),
        self_reported_hours_per_week=10,
        at=NOW,
    )
    assert est.source == "sessions"
    assert est.confidence == "high"


def test_falls_back_to_reviews_and_discloses_it_is_an_estimate():
    est = rf.estimate_speed(
        sessions=[], review_timestamps=stamps([1, 2, 3]),
        self_reported_hours_per_week=10, at=NOW,
    )
    assert est.source == "reviews"
    assert est.confidence == "medium"
    assert "推算" in est.detail, "由行为推算的数据必须写明是推算"


def test_falls_back_to_self_report_and_discloses_it_is_subjective():
    est = rf.estimate_speed(sessions=[], review_timestamps=[], self_reported_hours_per_week=8, at=NOW)
    assert est.source == "self_report"
    assert est.confidence == "low"
    assert "自报" in est.detail


def test_no_data_at_all_is_reported_not_guessed():
    est = rf.estimate_speed(sessions=[], review_timestamps=[], at=NOW)
    assert est.source == "none"
    assert est.ok is False
    assert "没有可用的速度数据" in est.detail


# ═══════════════════════════════════════
# 速度的算法
# ═══════════════════════════════════════


def test_sessions_speed_math():
    est = rf.estimate_speed(
        sessions=[
            {"at": (NOW - timedelta(days=1)).isoformat(), "minutes": 60},
            {"at": (NOW - timedelta(days=8)).isoformat(), "minutes": 60},
        ],
        review_timestamps=[], at=NOW, window_days=14,
    )
    # 120 分钟 ÷ 2 周 = 1 小时/周
    assert est.hours_per_week == pytest.approx(1.0, rel=1e-6)


def test_events_outside_window_are_excluded():
    inside = rf.estimate_speed(
        sessions=[], review_timestamps=stamps([1]), at=NOW, window_days=21
    )
    outside = rf.estimate_speed(
        sessions=[], review_timestamps=stamps([100]), at=NOW, window_days=21
    )
    assert inside.ok is True
    assert outside.ok is False


def test_event_count_scales_speed_linearly():
    one = rf.estimate_speed(sessions=[], review_timestamps=stamps([1]), at=NOW)
    three = rf.estimate_speed(sessions=[], review_timestamps=stamps([1, 2, 3]), at=NOW)
    assert three.hours_per_week == pytest.approx(one.hours_per_week * 3, rel=1e-6)


def test_self_report_passthrough():
    est = rf.estimate_speed(sessions=[], review_timestamps=[], self_reported_hours_per_week=7.5, at=NOW)
    assert est.hours_per_week == pytest.approx(7.5)


def test_broken_timestamps_are_ignored():
    est = rf.estimate_speed(
        sessions=[], review_timestamps=["不是时间", "", "2026-13-45T99:00:00"], at=NOW
    )
    assert est.source == "none"


# ═══════════════════════════════════════
# forecast 层
# ═══════════════════════════════════════


def make_forecast(**kw) -> rf.RiskForecast:
    params = dict(
        goal_text="数据结构期末", mastery={}, weeks_remaining=8, hours_per_day=2.0,
        sessions=[], review_timestamps=stamps([1, 2, 3, 4, 5]), at=NOW,
        # ⚠️ 显式传空记忆：否则 forecast 会去读真实的 data/ebbinghaus_memory.json，
        # 用例就依赖「外部文件现在长什么样」这种**会过期**的环境状态（同「别把基线写死」）。
        memories=[],
    )
    params.update(kw)
    return rf.forecast(**params)


def test_insufficient_data_does_not_guess():
    forecast = make_forecast(review_timestamps=[], sessions=[])
    assert forecast.status == "insufficient_data"
    assert forecast.verdict == "insufficient_data"
    assert "算不出预警" in forecast.summary
    assert any("不猜" in note for note in forecast.notes)


def test_every_trace_row_has_a_source():
    forecast = make_forecast()
    assert forecast.status == "ok"
    assert {"知识缺口学时", "学习速度", "按当前速度可完成", "判定"} <= {
        row["项"] for row in forecast.trace
    }
    for row in forecast.trace:
        assert row.get("来源"), row
        assert row.get("值") not in (None, ""), row


def test_knowledge_hours_come_from_planner_not_recomputed():
    forecast = make_forecast()
    # 图谱总学时 79.5 小时，掌握度全空 → 缺口就是全部
    assert forecast.hours_needed == pytest.approx(79.5, abs=0.3)
    row = [r for r in forecast.trace if r["项"] == "知识缺口学时"][0]
    assert "study_planner" in row["来源"]


def test_verdict_on_track_with_plenty_of_capacity():
    forecast = make_forecast(sessions=[], review_timestamps=[], self_reported_hours_per_week=40)
    assert forecast.verdict == "on_track"
    assert forecast.shortfall_hours <= 0


def test_verdict_at_risk_when_too_slow():
    forecast = make_forecast(review_timestamps=stamps([1]))
    assert forecast.verdict == "at_risk"
    assert forecast.delay_weeks > 0
    assert forecast.shortfall_hours > 0


def test_verdict_values_are_from_known_set():
    for kw in ({}, {"self_reported_hours_per_week": 40}, {"review_timestamps": []}):
        verdict = make_forecast(**kw).verdict
        assert verdict in {"on_track", "tight", "at_risk", "insufficient_data"}, verdict


def test_assignments_count_only_pending():
    done = make_forecast(assignments=[{"completed": True}] * 3)
    todo = make_forecast(assignments=[{"completed": False}] * 3)
    assert done.hours_for_assignments == 0
    assert todo.hours_for_assignments == pytest.approx(3 * rf.DEFAULT_ASSIGNMENT_MINUTES / 60)


def test_assignment_estimate_is_disclosed():
    forecast = make_forecast(assignments=[{"completed": False}])
    assert any("估算" in note for note in forecast.notes), "作业学时是估的，必须说明"


def test_missing_goal_is_reported_clearly():
    forecast = rf.forecast(
        goal_text="我想学做饭", mastery={}, weeks_remaining=8, sessions=[], at=NOW
    )
    assert forecast.status == "insufficient_data"
    assert "目标" in forecast.summary


def test_repeated_runs_are_identical():
    first = make_forecast().to_dict()
    for _ in range(3):
        assert make_forecast().to_dict() == first


# ═══════════════════════════════════════
# 学习会话记录（C 的写入端）
# ═══════════════════════════════════════
#
# 注意 patch 目标：会话文件的读写实现已迁到 ``study_session``，所以必须打在那里。
# 打在 ``risk_forecast`` 上会变成 no-op —— 测试不报错，但会写到**真实的**
# ``data/learning_sessions.json`` 里，污染演示数据。


def test_record_and_load_session(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "SESSIONS_FILE", tmp_path / "sessions.json")
    rf.record_session("tree_basic", 45, at=NOW)
    rf.record_session("graph_traversal", 30, at=NOW)

    rows = rf.load_sessions()
    assert [r["node_id"] for r in rows] == ["tree_basic", "graph_traversal"]
    assert rows[0]["minutes"] == 45


def test_recorded_sessions_drive_speed(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "SESSIONS_FILE", tmp_path / "sessions.json")
    rf.record_session("tree_basic", 120, at=NOW - timedelta(days=1))
    est = rf.estimate_speed(review_timestamps=[], at=NOW, window_days=7)
    assert est.source == "sessions"
    assert est.hours_per_week == pytest.approx(2.0, rel=1e-6)


def test_corrupt_sessions_file_is_tolerated(tmp_path, monkeypatch):
    path = tmp_path / "sessions.json"
    path.write_text("{ 不是合法 json", encoding="utf-8")
    monkeypatch.setattr(ss, "SESSIONS_FILE", path)
    assert rf.load_sessions() == []


def test_missing_sessions_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "SESSIONS_FILE", tmp_path / "nope.json")
    assert rf.load_sessions() == []


# ═══════════════════════════════════════
# 连续保留率 R(t) —— 2026-10-12 接进端点
# ═══════════════════════════════════════
#
# 此前 R(t) 只在 retention.py 内部给复习调度用，端点里**根本没有这个字段**，
# 以致文档里「事前预警会给出连续保留率」是一句没有落点的话。本组锁住四件事：
#   1. 空记忆不编造（count=0 且说明原因）；
#   2. R(t) 与「速度」相互独立 —— 算不出速度时 R(t) 依然在；
#   3. 截断要如实计数（truncated），不悄悄丢；
#   4. 每个 point 的字段可追溯到输入（保留率/稳定度/天数/风险线）。


class FakeMemory:
    """最小可用的记忆替身 —— 只带 retention.py 会读的字段。"""

    def __init__(self, node_id, node_name, days_ago, mastery_start=0.5, scores=()):
        self.node_id = node_id
        self.node_name = node_name
        self.first_learned_at = (NOW - timedelta(days=days_ago)).isoformat()
        self.last_reviewed_at = None
        self.mastery_start = mastery_start
        self.review_history = [
            {"date": (NOW - timedelta(days=days_ago)).isoformat(), "score": float(s)}
            for s in scores
        ]


def test_retention_snapshot_empty_is_reported_not_guessed():
    snap = rf.retention_snapshot([])
    assert snap["count"] == 0
    assert snap["points"] == []
    assert snap["mean_retention"] == 0.0 and snap["min_retention"] == 0.0
    assert snap["next_due_days"] is None
    assert "无从估计" in snap["note"], "没有记忆时必须说明原因，不能给个 0 冒充"
    assert snap["formula"] == "R(t) = exp(-Δt / S)"


def test_retention_snapshot_flags_at_risk_and_sorts_by_priority():
    snap = rf.retention_snapshot([
        FakeMemory("fresh", "刚学的", days_ago=0.2),
        FakeMemory("stale", "很久没碰", days_ago=120),
    ], at=NOW)
    assert snap["count"] == 2
    assert snap["at_risk"] >= 1
    assert snap["min_retention"] < snap["at_risk_threshold"]
    # 最急的（快忘光）排最前 —— 优先级 = (1−R) × 权重
    assert snap["points"][0]["node_id"] == "stale"
    assert snap["points"][0]["priority"] >= snap["points"][1]["priority"]


def test_retention_points_carry_traceable_fields():
    snap = rf.retention_snapshot([FakeMemory("tree_basic", "树的基本概念", days_ago=3)], at=NOW)
    row = snap["points"][0]
    for key in ("node_id", "node_name", "retention", "stability_days",
                "elapsed_days", "days_until_due", "at_risk", "priority"):
        assert key in row, f"R(t) 的每一项都要能回到输入：缺 {key}"
    assert row["retention"] <= 1.0 and row["retention"] > 0.0


def test_retention_snapshot_is_deterministic():
    mems = [FakeMemory("a", "甲", days_ago=2), FakeMemory("b", "乙", days_ago=40)]
    assert rf.retention_snapshot(mems, at=NOW) == rf.retention_snapshot(mems, at=NOW)


def test_retention_snapshot_truncates_and_discloses_the_remainder():
    mems = [FakeMemory(f"n{i}", f"点{i}", days_ago=i) for i in range(rf.RETENTION_TOP_N + 5)]
    snap = rf.retention_snapshot(mems, at=NOW)
    assert snap["count"] == rf.RETENTION_TOP_N + 5
    assert len(snap["points"]) == rf.RETENTION_TOP_N
    assert snap["truncated"] == 5, "截断必须如实计数，不能悄悄丢"


def test_forecast_carries_retention_even_when_speed_is_unknowable():
    """R(t) 与速度是两件独立的事 —— 没有速度也照样要给出「还记得多少」。"""
    forecast = make_forecast(
        review_timestamps=[], sessions=[], self_reported_hours_per_week=None,
        memories=[FakeMemory("tree_basic", "树的基本概念", days_ago=10)],
    )
    assert forecast.status == "insufficient_data"       # 速度确实算不出
    assert forecast.retention["count"] == 1             # 但 R(t) 在
    assert forecast.retention["points"][0]["node_id"] == "tree_basic"
    payload = forecast.to_dict()
    assert payload["retention"]["formula"] == "R(t) = exp(-Δt / S)"


def test_forecast_trace_discloses_retention_when_present():
    forecast = make_forecast(memories=[FakeMemory("dp", "动态规划", days_ago=5)])
    row = [r for r in forecast.trace if r["项"] == "记忆保留率 R(t)"]
    assert row, "有记忆时 R(t) 必须出现在可追溯依据里"
    assert "exp(-Δt/S)" in row[0]["来源"]
    assert any("度量" in n for n in forecast.notes), "要说明 R(t) 与复习提醒并存、互不改写"


def test_forecast_without_memories_keeps_retention_empty_and_silent():
    """没有记忆时不该凭空多出一条 R(t) 依据 —— 空就是空。"""
    forecast = make_forecast()
    assert forecast.retention["count"] == 0
    assert not [r for r in forecast.trace if r["项"] == "记忆保留率 R(t)"]

