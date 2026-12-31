"""掌握度回写测试（2026-09-21，P4-6 / 亮点二）。

盯住三条不肯让步的规则：

1. **不杜撰节点** —— 名称匹配不上、或**有歧义**时必须返回 ``None`` 并进 ``unmapped``。
   掌握度会被下游当成「已掌握」而剪掉整块内容，塞错比不更新更糟。
2. **一次成绩不能定生死** —— 单次满分不该把掌握度顶到 1.0。
   掌握度 1.0 会让学习方案把这一块整个剪掉，而它只说明「这次考得好」。
3. **回写要有据可查** —— 每次变更都要带来源、权重、改前改后。

另覆盖幂等（同一份作业重复导入不叠加）与存储往返。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from src.personalization import mastery_update as mu

NOW = datetime(2026, 9, 21, 12, 0, 0)


@pytest.fixture()
def tmp_store(tmp_path, monkeypatch):
    monkeypatch.setattr(mu.MasteryStore, "DATA_FILE", tmp_path / "mastery.json")
    return mu.MasteryStore()


def ev(label="sort_basic", score=0.9, source="practice", days_ago=0.0, **kw):
    return mu.Evidence(
        label=label, score=score, source=source,
        at=(NOW - timedelta(days=days_ago)).isoformat(), **kw,
    )


# ═══════════════════════════════════════
# 0. 先验强度必须有上界（否则掌握度会被冻结）
# ═══════════════════════════════════════


def test_prior_strength_has_a_ceiling(tmp_store):
    """历史证据再多，也不能把新成绩淹没。

    2026-09-21 实测发现：先验权重原为 ``3.0 ×(1 + 历史条数)`` 且**无上界**，
    积了 40 条证据的节点会把它推到 123 —— 一次满分对掌握度的影响不足 1%，
    等于永远冻结在旧值。症状是「怎么学都不动」，而系统看起来一切正常。
    """
    doc = tmp_store.load()
    doc["mastery"] = {"sort_basic": 0.5}
    doc["history"] = [
        {
            "at": "2026-08-01T10:00:00",
            "changes": [{"node_id": "sort_basic",
                         "evidence": [{"evidence_id": f"old:{i}"}]}],
        }
        for i in range(40)
    ]
    tmp_store.save(doc)

    res = tmp_store.apply([ev(label="sort_basic", score=1.0)], now=NOW)

    w_prior = res.changes[0]["prior_weight"]
    assert w_prior == pytest.approx(mu.PRIOR_STRENGTH * (1 + mu.PRIOR_HISTORY_CAP))
    assert w_prior < mu.PRIOR_STRENGTH * (1 + 40), "上界必须真的拦住线性增长"
    assert res.changes[0]["new"] > 0.5, "有上界后，新成绩必须仍能推动掌握度"


# ═══════════════════════════════════════
# 1. 不杜撰节点
# ═══════════════════════════════════════


def test_exact_id_and_name_match():
    assert mu.match_node("sort_basic") == "sort_basic"
    assert mu.match_node("排序的基本概念") == "sort_basic"


def test_ambiguous_names_return_none():
    """「图」「树」「遍历」都命中多个节点 —— 有歧义就不猜。"""
    for ambiguous in ("图", "树", "遍历"):
        assert mu.match_node(ambiguous) is None, ambiguous


def test_unrelated_names_return_none():
    for label in ("量子力学导论", "算法设计", "", "   ", "__nope__"):
        assert mu.match_node(label) is None, label


def test_unmapped_evidence_is_reported_with_reason():
    result = mu.fuse({}, [ev(label="量子力学导论", score=0.9)], now=NOW)
    assert len(result.unmapped) == 1
    assert result.unmapped[0]["label"] == "量子力学导论"
    assert "未回写" in result.unmapped[0]["reason"]
    assert result.changes == []


def test_explicit_node_id_bypasses_matching():
    result = mu.fuse({}, [ev(label="完全对不上的标题", node_id="sort_basic")], now=NOW)
    assert [c["node_id"] for c in result.changes] == ["sort_basic"]


# ═══════════════════════════════════════
# 2. 一次成绩不能定生死
# ═══════════════════════════════════════


def test_single_perfect_score_does_not_erase_history():
    """既有估计 0.5 + 一次满分 → 只小幅上升，不是直接变 1.0。"""
    result = mu.fuse({"sort_basic": 0.5}, [ev(score=1.0)], now=NOW)
    new = result.changes[0]["new"]
    assert 0.5 < new < 0.75, new


def test_without_prior_evidence_drives_value_but_is_capped():
    result = mu.fuse({}, [ev(score=1.0)], now=NOW)
    assert result.changes[0]["new"] == mu.MASTERY_CEIL
    assert mu.MASTERY_CEIL < 1.0, "上限必须低于 1 —— 否则会触发路径剪枝"


def test_floor_applies_to_terrible_scores():
    result = mu.fuse({"sort_basic": 0.5}, [ev(score=0.0)], now=NOW)
    assert result.changes[0]["new"] >= mu.MASTERY_FLOOR


def test_more_history_makes_estimate_more_stable():
    """历史证据越多，同一条新成绩带来的变化越小。"""
    fresh = mu.fuse({"sort_basic": 0.5}, [ev(score=1.0)], now=NOW, history_count={})
    seasoned = mu.fuse(
        {"sort_basic": 0.5}, [ev(score=1.0)], now=NOW,
        history_count={"sort_basic": 10},
    )
    assert abs(seasoned.changes[0]["delta"]) < abs(fresh.changes[0]["delta"])


# ═══════════════════════════════════════
# 3. 可追溯
# ═══════════════════════════════════════


def test_change_rows_are_traceable():
    result = mu.fuse({"sort_basic": 0.4}, [ev(score=0.9), ev(score=0.8, source="review")], now=NOW)
    row = result.changes[0]
    for key in ("node_id", "node_name", "old", "new", "delta", "evidence", "reason"):
        assert key in row, key
    assert len(row["evidence"]) == 2
    for item in row["evidence"]:
        assert {"label", "score", "source", "weight", "evidence_id"} <= set(item)


def test_source_weights_are_ordered_reviews_highest():
    weights = [
        mu.evidence_weight(ev(source=src), now=NOW)
        for src in ("review", "practice", "manual")
    ]
    assert weights[0] > weights[1] > weights[2]


def test_older_evidence_weighs_less():
    recent = mu.evidence_weight(ev(days_ago=0), now=NOW)
    old = mu.evidence_weight(ev(days_ago=60), now=NOW)
    assert old < recent
    # 半衰期 30 天 → 60 天前约剩 1/4
    assert old == pytest.approx(recent * 0.25, rel=1e-3)


def test_time_decay_is_robust_to_bad_timestamps():
    assert mu.time_decay("不是时间") == 1.0
    assert mu.time_decay("") == 1.0


# ═══════════════════════════════════════
# 幂等与存储
# ═══════════════════════════════════════


def test_same_evidence_id_is_skipped(tmp_store):
    item = ev(label="sort_basic", score=0.9)
    first = tmp_store.apply([item], now=NOW)
    assert first.changes, "首次应用应当生效"

    second = tmp_store.apply([item], now=NOW)
    assert second.changes == []
    assert item.evidence_id in second.skipped


def test_replay_of_a_batch_does_not_stack(tmp_store):
    """同一批证据重复导入，掌握度不再变化（幂等）。"""
    batch = [ev(label="sort_basic", score=0.9), ev(label="tree_basic", score=0.7)]
    first = tmp_store.apply(batch, now=NOW)
    snapshot = dict(first.mastery)

    again = tmp_store.apply(batch, now=NOW)
    assert again.mastery == snapshot, "重放不该叠加"


def test_store_roundtrip_and_current(tmp_store):
    tmp_store.apply([ev(label="sort_basic", score=1.0)], now=NOW)
    current = tmp_store.current()
    assert "sort_basic" in current
    assert 0 < current["sort_basic"] <= mu.MASTERY_CEIL


def test_current_feeds_study_planner(tmp_store):
    """`current()` 的输出必须能直接喂给学习方案的 mastery 入参。"""
    tmp_store.apply([ev(label="sort_basic", score=0.95)], now=NOW)
    mastery = tmp_store.current()
    assert all(isinstance(k, str) for k in mastery)
    assert all(isinstance(v, float) and 0 <= v <= 1 for v in mastery.values())

    from src.personalization.study_planner import study_planner

    plan = study_planner.plan(goal_text="数据结构期末", mastery=mastery, weeks_remaining=8)
    mastered_ids = {n["node_id"] for n in plan.gap}
    assert plan.status in {"ok", "infeasible", "already_mastered"}
    assert "sort_basic" not in mastered_ids or mastery["sort_basic"] < 0.7


def test_history_is_persisted(tmp_store):
    tmp_store.apply([ev(label="sort_basic", score=0.9)], now=NOW)
    doc = json.loads(mu.MasteryStore.DATA_FILE.read_text(encoding="utf-8"))
    assert doc["history"], "变更历史要落盘（可追溯）"
    # 2026-11-09：幂等键从 `applied` 挪到 `applied_ids`（见 MasteryStore 类文档）。
    # `applied` 归 mastery_store 的**留痕行**（list[dict]），本类不再往里写字符串 id ——
    # 两边共用一个字段时，只要用户点过「证据回写」，学习计时的掌握度回写就会
    # TypeError: unhashable type: 'dict'。断言跟着新字段走，语义没变：
    # 「应用过哪些证据 id 必须落盘，否则幂等失效」。
    assert doc["applied_ids"], "已应用的证据 id 要落盘（幂等靠它）"
    assert doc["history"][0]["changes"][0]["node_id"] == "sort_basic"


def test_history_counts_grow_with_evidence(tmp_store):
    tmp_store.apply([ev(label="sort_basic", score=0.9)], now=NOW)
    assert tmp_store.history_counts().get("sort_basic", 0) >= 1


def test_history_count_reaches_fuse(tmp_store, monkeypatch):
    """`apply` 必须把**累计**证据条数传给融合。

    这条盯的是一个曾经静默失效的防护：`_counts_from_history` 读错了落盘层级
    （从 ``history[i]["evidence"]`` 读，而证据实际挂在
    ``history[i]["changes"][j]["evidence"]``），于是先验强度**永远停在初始值**，
    「一次成绩定生死」的防护形同虚设 —— 而且不报错、不抛异常，只是数字默默地不对。
    """
    captured: dict = {}
    original = mu.fuse

    def spy(base, evidence, *, applied_ids=None, history_count=None, now=None):
        captured["history_count"] = dict(history_count or {})
        return original(base, evidence, applied_ids=applied_ids,
                        history_count=history_count, now=now)

    monkeypatch.setattr(mu, "fuse", spy)

    tmp_store.apply([ev(label="sort_basic", score=0.9, evidence_id="a1")], now=NOW)
    assert captured["history_count"].get("sort_basic", 0) == 0, "首条证据时还没有历史"

    tmp_store.apply([ev(label="sort_basic", score=0.8, evidence_id="a2")], now=NOW)
    assert captured["history_count"].get("sort_basic", 0) == 1, "第二条时应当已累计 1 条"


def test_corrupt_store_raises_instead_of_resetting(tmp_path, monkeypatch):
    """存储损坏必须报错 —— 静默重置会让学生以为掌握度丢了。"""
    path = tmp_path / "mastery.json"
    path.write_text("{ 不是 json", encoding="utf-8")
    monkeypatch.setattr(mu.MasteryStore, "DATA_FILE", path)
    with pytest.raises(mu.MasteryUpdateError):
        mu.MasteryStore().load()


def test_missing_store_is_empty_not_error(tmp_path, monkeypatch):
    monkeypatch.setattr(mu.MasteryStore, "DATA_FILE", tmp_path / "nope.json")
    store = mu.MasteryStore()
    assert store.current() == {}
    assert store.load()["applied"] == []


# ═══════════════════════════════════════
# 真实复习记录 → 证据
# ═══════════════════════════════════════


def test_review_events_convert_to_review_evidence():
    events = mu.evidence_from_reviews()
    for item in events:
        assert item.source == "review"
        assert 0 <= item.score <= 1
        assert item.node_id
        assert item.evidence_id.startswith("review:")
