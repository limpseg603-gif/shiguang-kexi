"""复习调度的口径与行为测试（2026-09-21，P4-6）。

重点不是「调度算法本身」——那是老代码，本轮不动 —— 而是两件**曾经漏掉的事**：

1. **零 emoji**：`get_today_reviews()` 的 `urgency` 原本返回 ``'🔴 严重逾期'`` 这类
   带 emoji 的文本，而模板是 ``x-text="r.urgency"`` 直接渲染 → 页面上真的会出现 emoji，
   违反「全站零 emoji」这条硬约束。之前没被发现，是因为**这条路径从没被断言过**：
   没有到期项时列表为空，别处的「零 emoji」断言就假绿了。
   现在把 `level`（给前端上色）与 `urgency`（纯文字）拆开，两者都不允许带 emoji。

2. **三档语义可判**：critical / due / today 必须能按 `days_overdue` 判出来，
   且 `level` 取值稳定（前端按它上色，不靠猜文本）。

测试用临时数据文件，**绝不碰 data/ebbinghaus_memory.json**。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from src.personalization import memory_scheduler as ms


def has_emoji(text: str) -> bool:
    """与前端 e2e 的判定口径一致（保留的排版符号不算）。"""
    allowed = {0x25CB, 0x25CF, 0x2713, 0x2715, 0x226B, 0x2016, 0x2192, 0x00B7}
    for ch in text:
        code = ord(ch)
        picto = (
            (0x1F000 <= code <= 0x1FAFF)
            or (0x2300 <= code <= 0x23FF)
            or (0x2600 <= code <= 0x27BF)
            or code in (0xFE0F, 0x200D)
        )
        if picto and code not in allowed:
            return True
    return False


@pytest.fixture()
def scheduler(tmp_path, monkeypatch):
    """把数据文件指到临时目录 —— 不污染真实复习记录。"""
    monkeypatch.setattr(ms.EbbinghausScheduler, "DATA_FILE", tmp_path / "mem.json")
    return ms.EbbinghausScheduler()


def _set_due(scheduler, node_id: str, days_overdue: int) -> None:
    """把某知识点的下次复习时间挪到 `days_overdue` 天前。"""
    when = datetime.now() - timedelta(days=days_overdue)
    scheduler._memories[node_id].next_review_at = when.isoformat()
    scheduler._save()


# ═══════════════════════════════════════
# 零 emoji（本轮修的口径违规）
# ═══════════════════════════════════════


def test_urgency_and_advice_have_no_emoji(scheduler):
    scheduler.record_learning("tree", "树", mastery=0.6)
    _set_due(scheduler, "tree", 5)

    reviews = scheduler.get_today_reviews()
    assert reviews, "刚设为逾期，应当出现在今日复习里"
    for item in reviews:
        assert not has_emoji(item["urgency"]), item["urgency"]
        assert not has_emoji(item["node_name"])

    advice = scheduler.record_review("tree", 0.9)["advice"]
    assert not has_emoji(advice), advice
    assert not has_emoji(scheduler.record_review("tree", 0.6)["advice"])
    assert not has_emoji(scheduler.record_review("tree", 0.1)["advice"])


def test_urgency_is_plain_text(scheduler):
    scheduler.record_learning("tree", "树")
    _set_due(scheduler, "tree", 5)
    urgency = scheduler.get_today_reviews()[0]["urgency"]
    assert isinstance(urgency, str) and urgency
    assert urgency.strip() == urgency, f"不应有首尾空白：{urgency!r}"
    assert not has_emoji(urgency)


# ═══════════════════════════════════════
# 三档语义（level 供前端上色）
# ═══════════════════════════════════════


@pytest.mark.parametrize(
    "days_overdue,expected",
    [(0, "today"), (1, "due"), (3, "due"), (4, "critical"), (30, "critical")],
)
def test_level_matches_overdue_days(scheduler, days_overdue, expected):
    node = f"n{days_overdue}"
    scheduler.record_learning(node, f"知识点{days_overdue}")
    _set_due(scheduler, node, days_overdue)

    found = [r for r in scheduler.get_today_reviews() if r["node_id"] == node]
    assert found, f"{days_overdue} 天逾期应当出现在列表里"
    assert found[0]["level"] == expected, f"{days_overdue} 天 → {found[0]['level']}"
    assert not has_emoji(found[0]["urgency"])


def test_level_is_one_of_three_known_values(scheduler):
    for i in range(4):
        scheduler.record_learning(f"k{i}", f"点{i}")
        _set_due(scheduler, f"k{i}", i)
    for item in scheduler.get_today_reviews():
        assert item["level"] in {"critical", "due", "today"}, item["level"]


# ═══════════════════════════════════════
# 行为不变式（改文案不该动逻辑）
# ═══════════════════════════════════════


def test_future_review_not_included(scheduler):
    scheduler.record_learning("later", "还没到期")
    scheduler._memories["later"].next_review_at = (
        datetime.now() + timedelta(days=5)
    ).isoformat()
    assert [r for r in scheduler.get_today_reviews() if r["node_id"] == "later"] == []


def test_review_advances_interval_on_high_score(scheduler):
    scheduler.record_learning("tree", "树")
    result = scheduler.record_review("tree", 0.9)
    assert result["status"] == "advanced"
    assert result["interval_days"] == ms.EBBINGHAUS_INTERVALS[1]


def test_review_retreats_interval_on_low_score(scheduler):
    scheduler.record_learning("tree", "树")
    scheduler.record_review("tree", 0.9)  # 先推进一格
    result = scheduler.record_review("tree", 0.1)
    assert result["status"] == "retreated"
    assert result["interval_days"] == ms.EBBINGHAUS_INTERVALS[0]


def test_review_unknown_node_is_reported_not_crashed(scheduler):
    result = scheduler.record_review("__nope__", 0.5)
    assert result["status"] == "not_found"


def test_stats_shape(scheduler):
    scheduler.record_learning("tree", "树", mastery=0.9)
    stats = scheduler.get_stats()
    assert set(stats) >= {
        "total_knowledge_points", "mastered", "mastery_rate", "today_reviews", "at_risk"
    }
    assert stats["total_knowledge_points"] == 1


def test_persistence_roundtrip(scheduler, tmp_path, monkeypatch):
    scheduler.record_learning("tree", "树", mastery=0.7)
    scheduler.record_review("tree", 0.9)

    again = ms.EbbinghausScheduler()  # 同一个临时文件
    assert "tree" in again._memories
    assert again._memories["tree"].review_count == 1


def test_external_file_change_is_picked_up(scheduler, monkeypatch):
    """外部改过数据文件后，下一次读取必须看到新内容。

    踩过的坑（2026-09-21）：用脚本重置 `data/ebbinghaus_memory.json` 之后，
    常驻服务里的单例仍是启动时的快照，「今日复习」继续显示旧数据 ——
    看起来像「重置没生效」。根因是**单例只在启动时加载一次**。
    """
    import json
    import time

    scheduler.record_learning("tree", "树")
    assert {r["node_id"] for r in scheduler.get_today_reviews()} == {"tree"}

    time.sleep(0.02)  # 让 mtime 确实变化（避免同一次写时间戳相同）
    path = ms.EbbinghausScheduler.DATA_FILE
    path.write_text(
        json.dumps({
            "external": {
                "node_id": "external",
                "node_name": "外部写入",
                "first_learned_at": datetime.now().isoformat(),
                "review_count": 0,
                "last_reviewed_at": None,
                "next_review_at": datetime.now().isoformat(),
                "mastery_estimate": 0.5,
                "review_history": [],
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    names = {r["node_id"] for r in scheduler.get_today_reviews()}
    assert names == {"external"}, f"应当看到外部写入的数据，实际 {names}"


def test_own_writes_sync_mtime(scheduler):
    """自己写入后要把 mtime 同步进来 —— 否则下一次读会白跑一次重载。"""
    scheduler.record_learning("tree", "树")
    assert scheduler._loaded_mtime == pytest.approx(
        ms.EbbinghausScheduler.DATA_FILE.stat().st_mtime, abs=1e-6
    )

    scheduler.record_review("tree", 0.9)
    assert scheduler._loaded_mtime == pytest.approx(
        ms.EbbinghausScheduler.DATA_FILE.stat().st_mtime, abs=1e-6
    )
