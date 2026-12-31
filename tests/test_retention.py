"""连续保留率 R(t) 的测试（2026-09-21，P4-6）。

盯住四件事：
  * **单调性与边界** —— t=0 时 R=1；随 t 单调递减；永不为负、不越界。
  * **S 的意义可验证** —— 复习得好的稳定度必须**严格大于**复习得差的；
    且 S 有下界（否则一次失败会把「能记住多久」压到 0，学生再怎么学都推不动）。
  * **可复现**（与项目既有约定一致）—— 同一历史必须给出同一 R(t)。
  * **可追溯** —— `explain()` 要能把结论拆回具体输入（对应亮点二的验证要求：
    预测结论必须能追溯到具体输入项）。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from src.personalization import retention as R


class FakeMemory:
    """只带 R(t) 需要的字段 —— 测试不该被 KnowledgeMemory 的其他状态牵着走。"""

    def __init__(self, node_id="n1", mastery_start=0.5, learned_days_ago=0.0,
                 reviews=None, last_reviewed_days_ago=None):
        now = datetime.now()
        self.node_id = node_id
        self.node_name = f"知识点{node_id}"
        self.mastery_start = mastery_start
        self.first_learned_at = (now - timedelta(days=learned_days_ago)).isoformat()
        self.last_reviewed_at = (
            (now - timedelta(days=last_reviewed_days_ago)).isoformat()
            if last_reviewed_days_ago is not None else None
        )
        self.review_history = list(reviews or [])


def review(score: float, days_ago: float = 0.0) -> dict:
    return {"date": (datetime.now() - timedelta(days=days_ago)).isoformat(), "score": score}


# ═══════════════════════════════════════
# 边界与单调性
# ═══════════════════════════════════════


def test_just_contacted_retention_is_one():
    mem = FakeMemory(learned_days_ago=0.0)
    assert R.retention(mem) == pytest.approx(1.0, abs=1e-6)


def test_retention_decreases_monotonically():
    values = [R.retention(FakeMemory(learned_days_ago=d)) for d in (0, 1, 3, 7, 15, 30)]
    assert all(a > b for a, b in zip(values, values[1:])), values


def test_retention_stays_in_unit_interval():
    for days in (0, 0.5, 1, 100, 3650):
        value = R.retention(FakeMemory(learned_days_ago=days))
        assert 0 < value <= 1.0, (days, value)


def test_matches_exponential_formula():
    mem = FakeMemory(learned_days_ago=2.0)
    s = R.stability(mem)
    assert R.retention(mem) == pytest.approx(math.exp(-2.0 / s), rel=1e-9)


# ═══════════════════════════════════════
# 稳定度 S 的意义
# ═══════════════════════════════════════


def test_good_reviews_increase_stability():
    weak = FakeMemory(reviews=[review(0.2), review(0.3)])
    strong = FakeMemory(reviews=[review(0.95), review(0.9)])
    assert R.stability(strong) > R.stability(weak)


def test_stability_has_floor_even_after_total_forgetting():
    """一次失败复习不能把 S 压到 0 —— 否则 R(t) 永远接近 0，怎么复习都推不动。"""
    mem = FakeMemory(reviews=[review(0.0) for _ in range(10)])
    assert R.stability(mem) >= R.MIN_STABILITY


def test_stability_is_bounded_above():
    mem = FakeMemory(reviews=[review(1.0) for _ in range(50)])
    assert R.stability(mem) <= R.MAX_STABILITY


def test_higher_starting_mastery_means_higher_stability():
    solid = FakeMemory(mastery_start=0.9)
    shaky = FakeMemory(mastery_start=0.1)
    assert R.stability(solid) > R.stability(shaky)


def test_stability_ignores_review_order_only_in_aggregate():
    """S 是历次得分的乘积 —— 顺序不该影响结果（乘法可交换）。"""
    a = FakeMemory(reviews=[review(0.9), review(0.2), review(0.6)])
    b = FakeMemory(reviews=[review(0.6), review(0.9), review(0.2)])
    assert R.stability(a) == pytest.approx(R.stability(b))


# ═══════════════════════════════════════
# 可复现与可追溯
# ═══════════════════════════════════════


def test_repeated_calls_are_identical():
    """同一时刻 + 同一历史 = 同一结果。

    **必须显式传 ``at``**：不传的话每次调用都取 ``datetime.now()``，两次之间时间在走，
    浮点结果会有极小差异（实测约 1e-11）。这不是缺陷，但它说明一个约定 ——
    *同一次计算里比较多个知识点的 R(t)，必须用同一个时刻*，
    否则「确定性」这个说法就站不住。批量场景请用 ``rank(at=...)``。
    """
    mem = FakeMemory(reviews=[review(0.9, 5), review(0.7, 2)])
    at = datetime.now()
    first = R.retention(mem, at=at)
    for _ in range(5):
        assert R.retention(mem, at=at) == first


def test_rank_is_deterministic_on_tie():
    """同分值同权重时按 node_id 字典序 —— 不依赖容器迭代顺序。"""
    today = datetime.now()
    mems = [FakeMemory(node_id=n, learned_days_ago=3.0) for n in ("c", "a", "b")]
    order1 = [row["node_id"] for row in R.rank(mems, at=today)]
    order2 = [row["node_id"] for row in R.rank(list(reversed(mems)), at=today)]
    assert order1 == order2 == ["a", "b", "c"]


def test_explain_traces_every_input():
    mem = FakeMemory(mastery_start=0.6, learned_days_ago=4.0, reviews=[review(0.9, 4)])
    info = R.explain(mem)
    assert info["review_scores"] == [0.9]
    assert info["review_count"] == 1
    assert info["mastery_start"] == pytest.approx(0.6)
    assert "R(t) = exp(-Δt / S)" in info["formula"]
    # 结论必须能拆回输入：说明里要出现起始掌握度、复习次数、S 与 R 本身
    for token in ("起始掌握度", "次复习", "S =", "R ="):
        assert token in info["trace"], info["trace"]


def test_explain_handles_no_reviews():
    info = R.explain(FakeMemory())
    assert info["review_count"] == 0
    assert info["review_scores"] == []
    assert "无" in info["trace"]


# ═══════════════════════════════════════
# 复习时点与优先级
# ═══════════════════════════════════════


def test_days_until_due_is_positive_for_fresh_memory():
    assert R.days_until(FakeMemory(learned_days_ago=0.0)) > 0


def test_days_until_due_goes_negative_when_past_target():
    assert R.days_until(FakeMemory(learned_days_ago=30.0)) < 0


def test_due_at_uses_target_retention():
    mem = FakeMemory(learned_days_ago=0.0)
    moment = R.due_at(mem, target=0.5)
    assert moment is not None
    # 到达该时刻时，保留率应约等于目标（容许浮点误差）
    assert R.retention(mem, at=moment) == pytest.approx(0.5, abs=1e-6)


def test_invalid_target_rejected():
    with pytest.raises(ValueError):
        R.days_until(FakeMemory(), target=1.0)
    with pytest.raises(ValueError):
        R.days_until(FakeMemory(), target=0.0)


def test_priority_prefers_almost_forgotten():
    fresh = FakeMemory(node_id="fresh", learned_days_ago=0.0)
    stale = FakeMemory(node_id="stale", learned_days_ago=20.0)
    assert R.priority(stale) > R.priority(fresh)


def test_weight_scales_priority():
    mem = FakeMemory(learned_days_ago=3.0)
    assert R.priority(mem, weight=2.0) == pytest.approx(R.priority(mem, weight=1.0) * 2, rel=1e-6)


def test_rank_puts_at_risk_memories_first():
    mems = [
        FakeMemory(node_id="ok", learned_days_ago=0.1),
        FakeMemory(node_id="risk", learned_days_ago=15.0),
    ]
    rows = R.rank(mems)
    assert rows[0]["node_id"] == "risk"
    assert rows[0]["at_risk"] is True
    assert rows[1]["at_risk"] is False


def test_rank_weight_can_promote_a_node():
    mems = [
        FakeMemory(node_id="a", learned_days_ago=2.0),
        FakeMemory(node_id="b", learned_days_ago=2.5),
    ]
    plain = R.rank(mems)
    boosted = R.rank(mems, weights={"a": 5.0})
    assert plain[0]["node_id"] == "b", "不设权重时 b 更该复习"
    assert boosted[0]["node_id"] == "a", "a 权重高 5 倍后应排到前面"


def test_missing_timestamps_do_not_crash():
    class Bare:
        node_id = "bare"
        node_name = "空"
        mastery_start = 0.5
        first_learned_at = ""
        last_reviewed_at = None
        review_history = []

    assert R.retention(Bare()) == pytest.approx(1.0)
    assert R.elapsed_days(Bare()) == 0.0
    assert R.due_at(Bare()) is None
