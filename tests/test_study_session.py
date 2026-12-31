"""学习会话记账的测试（2026-09-21，P4-6）。

这一层要盯住的是**真实性**，所以断言集中在四件事：

1. **服务端时钟**：时长由 ``finish`` 时刻与 ``start`` 时刻相减得到。接口里
   根本不存在「我学了多久」这个输入项 —— 这里的测试也构造不出它来，
   这正是设计要的结果。
2. **计时器不被客户端动作重置**：重复点「开始」不刷新起点。
3. **没到门槛不落盘**：会话文件里**不能出现**任何记录（记了就稀释速度估计）。
4. **闭环联动不冒充测评**：写进掌握度的得分 ≤ 0.7，来源标为 ``study_session``。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import json

import pytest

from src.personalization import mastery_update as mu
from src.personalization import study_session as ss

NOW = datetime(2026, 9, 21, 10, 0, 0)
#: 图谱真实节点：0.5 小时 → 门槛 15 分钟 / 日上限 60 分钟
SMALL = "sort_basic"
#: 图谱真实节点：3.0 小时 → 门槛 45 分钟 / 日上限 180 分钟
LARGE = "shortest_path"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """**所有测试都隔离到临时目录** —— 会话文件与掌握度存储都不碰真实数据。"""
    monkeypatch.setattr(ss, "SESSIONS_FILE", tmp_path / "learning_sessions.json")
    monkeypatch.setattr(mu.MasteryStore, "DATA_FILE", tmp_path / "mastery.json")
    return tmp_path


def at(**kw) -> datetime:
    return NOW + timedelta(**kw)


# ═══════════════════════════════════════
# 开始
# ═══════════════════════════════════════


def test_unknown_node_is_rejected():
    """图谱里没有的 id 不能计时长 —— 没有学时就算不出门槛，也就无从判定真实性。"""
    with pytest.raises(ss.StudySessionError):
        ss.start_session("no_such_node", at=NOW)


def test_name_instead_of_id_is_accepted():
    """接口接受**知识点名称**，不只接受 id。

    为什么：界面上的清单是异步加载的，用户完全可能在清单到位之前就点进来 ——
    那时前端还转不出 id。让接口宽容一点，比让调用方猜时序靠谱。
    """
    res = ss.start_session("排序的基本概念", at=NOW)

    assert res["ok"] is True
    assert res["pending"]["node_id"] == SMALL, "pending 里必须存解析后的图谱 id"


def test_finish_accepts_name_too():
    ss.start_session(SMALL, at=NOW)
    res = ss.finish_session("排序的基本概念", at=at(minutes=20))

    assert res["ok"] is True
    assert ss.load_sessions()[0]["node_id"] == SMALL


def test_ambiguous_name_is_rejected_instead_of_guessed():
    """名称有歧义时要报错 —— 猜错等于给另一个知识点的时长记账。"""
    with pytest.raises(ss.StudySessionError):
        ss.start_session("遍历", at=NOW)  # 图谱里多个节点含「遍历」


def test_start_records_server_timestamp_and_guard():
    res = ss.start_session(SMALL, at=NOW)

    assert res["ok"] is True
    assert res["pending"]["started_at"] == NOW.isoformat(timespec="seconds")
    assert res["guard"]["required_minutes"] == pytest.approx(15.0)
    assert "至少 15 分钟" in res["message"]


def test_repeated_start_does_not_reset_the_timer():
    """重复点「开始」不能刷新起点 —— 否则计时器由客户端动作控制，就白做了。"""
    ss.start_session(SMALL, at=NOW)
    again = ss.start_session(SMALL, at=at(minutes=5))

    assert again["resumed"] is True
    assert again["pending"]["started_at"] == NOW.isoformat(timespec="seconds")


def test_start_while_another_node_is_running_conflicts():
    ss.start_session(SMALL, at=NOW)
    res = ss.start_session(LARGE, at=at(minutes=1))

    assert res["ok"] is False
    assert res["conflict"] is True
    assert "先把它结束掉" in res["message"]


def test_cooldown_blocks_immediate_restart():
    """结束 → 立刻开始 → 立刻结束的连点循环要被挡住。"""
    ss.start_session(SMALL, at=NOW)
    ss.finish_session(SMALL, at=at(minutes=20))
    res = ss.start_session(SMALL, at=at(minutes=20, seconds=30))

    assert res["ok"] is False
    assert res["cooldown"] > 0
    assert "歇" in res["message"]


def test_force_skips_cooldown_but_not_threshold():
    ss.start_session(SMALL, at=NOW)
    ss.finish_session(SMALL, at=at(minutes=20))

    forced = ss.start_session(SMALL, at=at(minutes=20, seconds=30), force=True)
    assert forced["ok"] is True

    # 但门槛不接受覆盖：立刻结束仍然不算数
    short = ss.finish_session(SMALL, at=at(minutes=21))
    assert short["ok"] is False


# ═══════════════════════════════════════
# 结束：门槛
# ═══════════════════════════════════════


def test_finish_without_pending_raises():
    with pytest.raises(ss.StudySessionError):
        ss.finish_session(SMALL, at=NOW)


def test_finish_wrong_node_raises():
    ss.start_session(SMALL, at=NOW)
    with pytest.raises(ss.StudySessionError):
        ss.finish_session(LARGE, at=at(minutes=20))


def test_too_short_writes_nothing_at_all():
    """**核心断言**：点一下就完成 —— 会话文件必须一动不动。"""
    ss.start_session(LARGE, at=NOW)  # 门槛 45 分钟
    res = ss.finish_session(LARGE, at=at(minutes=4))

    assert res["ok"] is False
    assert res["applied_minutes"] == 0.0
    assert ss.load_sessions() == [], "没到门槛不能落盘，否则会稀释速度估计"
    assert ss.load_pending() is not None, "要保留会话，学生接着学"
    assert ss.load_pending()["attempts"] == 1


def test_continue_after_short_attempt_succeeds_once():
    """接着学到达标 —— 只记一次，且用真实流逝的全部时长。"""
    ss.start_session(LARGE, at=NOW)
    ss.finish_session(LARGE, at=at(minutes=5))      # 太短
    res = ss.finish_session(LARGE, at=at(minutes=50))  # 接着学

    assert res["ok"] is True
    rows = ss.load_sessions()
    assert len(rows) == 1
    assert rows[0]["elapsed_minutes"] == pytest.approx(50.0)
    assert rows[0]["started_at"] == NOW.isoformat(timespec="seconds")
    assert ss.load_pending() is None


def test_elapsed_comes_from_clock_not_from_any_claim():
    """时长只有「两个服务端时刻相减」这一个来源 —— 接口里没有可声称的字段。"""
    ss.start_session(SMALL, at=NOW)
    res = ss.finish_session(SMALL, at=at(minutes=12))

    assert res["ok"] is False, "12 分钟没到 15 分钟门槛"
    assert res["verdict"]["elapsed_minutes"] == pytest.approx(12.0)


def test_day_long_span_is_capped_and_says_so():
    """挂机一整天：记账被截断，但原始流逝如实保留。"""
    ss.start_session(SMALL, at=NOW)
    res = ss.finish_session(SMALL, at=at(hours=24))

    assert res["ok"] is True
    assert res["verdict"]["capped"] is True
    assert res["verdict"]["elapsed_minutes"] == pytest.approx(24 * 60)
    assert res["applied_minutes"] == pytest.approx(60.0), "被日上限截断（60 分钟）"


# ═══════════════════════════════════════
# 结束：单日上限
# ═══════════════════════════════════════


def test_daily_cap_rejects_and_clears_pending():
    ss.record_session(SMALL, 60.0, at=at(hours=-1))  # 今天已记满（上限 60）

    ss.start_session(SMALL, at=NOW, force=True)
    res = ss.finish_session(SMALL, at=at(minutes=30))

    assert res["ok"] is False
    assert res["verdict"]["level"] == "daily_cap"
    assert ss.load_pending() is None, "今天再来也没意义，会话要清掉"
    assert len(ss.load_sessions()) == 1, "只剩此前那一条"


def test_daily_cap_truncates_partial_remainder():
    """剩 10 分钟额度就记 10 分钟 —— 学生的投入不被整条抹掉。"""
    ss.record_session(SMALL, 50.0, at=at(hours=-1))

    ss.start_session(SMALL, at=NOW, force=True)
    res = ss.finish_session(SMALL, at=at(minutes=30))

    assert res["ok"] is True
    assert res["verdict"]["capped"] is True
    assert res["applied_minutes"] == pytest.approx(10.0)


def test_minutes_accepted_today_counts_only_today():
    ss.record_session(SMALL, 30.0, at=at(days=-1))
    ss.record_session(SMALL, 20.0, at=at(minutes=-10))

    assert ss.minutes_accepted_today(SMALL, at=NOW) == pytest.approx(20.0)


# ═══════════════════════════════════════
# 闭环联动
# ═══════════════════════════════════════


def test_finished_session_writes_mastery_evidence():
    ss.start_session(LARGE, at=NOW)
    res = ss.finish_session(LARGE, at=at(minutes=50))

    assert res["ok"] is True
    assert res["mastery"]["changes"], "达门槛的学习应当联动掌握度"
    change = res["mastery"]["changes"][0]
    assert change["node_id"] == LARGE
    assert change["new"] <= 0.7, "时长只说明投入，不能冒充测评得分"

    stored = mu.MasteryStore()
    doc = stored.load()
    assert LARGE in doc["mastery"]
    row = doc["history"][-1]["changes"][0]["evidence"][0]
    assert row["source"] == "study_session"


def test_mastery_evidence_is_idempotent():
    """同一会话重复回写不能叠加（幂等键 = session:节点:结束时刻）。

    同时要证明幂等**没有退化成「不再更新」**：换一次真实会话仍然生效。
    """
    guard = ss.guard_for_node(LARGE)
    verdict = ss.session_guard.Verdict(
        accepted=True, minutes=50.0, elapsed_minutes=50.0,
        required_minutes=45.0, shortfall_minutes=0.0, capped=False,
        keep_pending=False, level="ok", reason="",
    )

    ss.start_session(LARGE, at=NOW)
    first = ss.finish_session(LARGE, at=at(minutes=50))
    assert first["mastery"]["changes"], "第一次应当生效"

    repeat = ss._apply_mastery(LARGE, verdict, guard, at(minutes=50))
    assert not repeat["changes"], "同一会话的第二次回写要被幂等键挡住"
    assert "跳过" in repeat["summary"]

    # 阳性对照：另一次真实会话（不同结束时刻）必须能生效
    ss.start_session(LARGE, at=at(minutes=55), force=True)
    second = ss.finish_session(LARGE, at=at(minutes=110))
    assert second["ok"] is True
    assert second["mastery"]["changes"], "不同会话必须能叠加，否则幂等等于停止更新"


def test_mastery_write_survives_legacy_applied_rows(isolated, monkeypatch):
    """``applied`` 是**记录字典列表**时，掌握度回写不能崩。

    2026-11-09 事故：同一个 ``data/mastery.json`` 有两个写入口 ——
    ``mastery_store`` 把 ``applied`` 定义成 ``[{"node_id":…, "at":…}]``（留痕），
    而 ``MasteryStore.apply`` 曾把它当**字符串证据 id 集合**用
    （``applied_ids=set(doc["applied"])``）。只要用户点过「证据回写」，
    学习计时结束时的掌握度更新就会抛 ``TypeError: unhashable type: 'dict'``，
    并被 ``_apply_mastery`` 的兜底吞成一条 WARNING —— 界面看起来「算过了」，
    实际一个字都没写进掌握度。

    这条用例把真实文件的形状摆进去：``applied`` 是 dict 行、没有 ``evidence_id``。
    期望：回写成功、``applied`` 原样不动（另一个模块的契约）、幂等键落到 ``applied_ids``。
    """
    store_file = isolated / "mastery.json"
    legacy = {
        "mastery": {"binary_tree": 0.55},
        "applied": [
            {"node_id": "binary_tree", "node_name": "二叉树", "score": 0.55,
             "source": "self_report", "before": 0.0, "after": 0.33,
             "at": "2026-10-26T18:29:26", "by": "demo"},
        ],
    }
    store_file.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    ss.start_session(LARGE, at=NOW)
    res = ss.finish_session(LARGE, at=at(minutes=50))

    assert res["ok"] is True
    assert res["mastery"]["ok"] is True, f"回写不该失败：{res['mastery'].get('note')}"
    assert res["mastery"]["changes"], "达门槛的学习仍然要写进掌握度"

    doc = json.loads(store_file.read_text(encoding="utf-8"))
    assert isinstance(doc["applied"], list) and isinstance(doc["applied"][0], dict), \
        "不得把 mastery_store 的留痕行改写成字符串"
    assert doc["applied"] == legacy["applied"], "留痕行必须原样保留"
    assert doc["applied_ids"], "幂等键要落在独立字段上"
    assert LARGE in doc["mastery"]


def test_mastery_write_failure_does_not_lose_the_session(monkeypatch):
    """记账成功但掌握度写失败：不能回滚掉会话（学生的投入已经发生了）。"""
    def boom(*_a, **_kw):
        raise RuntimeError("存储坏了")

    monkeypatch.setattr(mu.store, "apply", boom)

    ss.start_session(LARGE, at=NOW)
    res = ss.finish_session(LARGE, at=at(minutes=50))

    assert res["ok"] is True
    assert len(ss.load_sessions()) == 1
    assert "会话已记录" in res["mastery"]["note"]


# ═══════════════════════════════════════
# 其他
# ═══════════════════════════════════════


def test_record_session_keeps_pending(tmp_path):
    """低层写入端不能把「进行中」的会话顺手抹掉 —— 旧实现是整文件覆盖，会抹。"""
    ss.start_session(SMALL, at=NOW)
    ss.record_session(LARGE, 30.0, at=NOW)

    assert ss.load_pending() is not None
    assert ss.load_pending()["node_id"] == SMALL


def test_cancel_session_does_not_record():
    ss.start_session(SMALL, at=NOW)
    ss.cancel_session()

    assert ss.load_pending() is None
    assert ss.load_sessions() == []


def test_pending_started_at_unparseable_is_discarded(tmp_path):
    path = tmp_path / "learning_sessions.json"
    path.write_text(
        '{"sessions": [], "pending": {"node_id": "%s", "started_at": "???"}}' % SMALL,
        encoding="utf-8",
    )
    with pytest.raises(ss.StudySessionError):
        ss.finish_session(SMALL, at=NOW)
    assert ss.load_pending() is None, "起点不可解析就不猜，作废并要求重新开始"


# ═══════════════════════════════════════
# HTTP 端点：结束计时
# ═══════════════════════════════════════
#
# 为什么要单独测这一层：``/api/student/study-session/finish`` 此前**没有任何
# 测试或脚本调过**（11-03 巡检发现，全部 tests/scripts 里搜不到该路径）。
# 而它正是「结束计时 → 结算分钟数 → 回写掌握度 → 排进复习」的落点，
# 也是曾出过「把会话 id 当知识点名传」的地方。模块级测试覆盖不到端点的
# 三层语义：门槛不是错误（200 + ok=false）、会话失效不是 500、幂等不重复入账。


@pytest.fixture()
def api(isolated, tmp_path, monkeypatch):
    """带合法会话的 TestClient；艾宾浩斯存储也隔离，别污染演示数据。"""
    from src.personalization.memory_scheduler import ebbinghaus

    monkeypatch.setattr(ebbinghaus, "_path", tmp_path / "ebbinghaus_memory.json")

    from tests.authkit import authed_client

    with authed_client() as client:
        yield client


def _start(minutes_ago: float) -> dict:
    """按「分钟前开始」造一次计时 —— 端点用的是服务端 now()。"""
    res = ss.start_session(SMALL, at=datetime.now() - timedelta(minutes=minutes_ago))
    assert res["ok"] is True, res
    return res["pending"]


def test_finish_without_pending_returns_404(api):
    """没有正在计时的会话 → 404，且要给一句能照做的话。"""
    resp = api.post("/api/student/study-session/finish", json={"content": "随便写点笔记内容"})

    assert resp.status_code == 404
    detail = resp.json().get("detail") or ""
    assert "开始" in detail, f"detail 没有指路：{detail!r}"


def test_finish_rejects_short_content_and_keeps_pending(api):
    """产物不足是**门**不是错误：200 + ok=false，会话保留，学生可以接着写。"""
    _start(minutes_ago=20)
    # 界面传的是 node_id（它手里只有知识点名），端点据此反查会话 id
    resp = api.post(
        "/api/student/study-session/finish", json={"node_id": SMALL, "content": "太短"}
    )

    assert resp.status_code == 200, "门槛不该用 4xx 表达，否则界面只能甩红条"
    body = resp.json()
    assert body["ok"] is False
    assert body["verdict"]["level"] == "content"
    assert "至少" in (body.get("message") or "")
    assert ss.load_pending() is not None, "内容不够不该丢掉这次计时"
    assert ss.load_sessions() == [], "没通过门槛就不能落盘"


def test_finish_below_threshold_does_not_record(api):
    """学时不够 → 不记账，且如实报差额。"""
    _start(minutes_ago=2)
    resp = api.post(
        "/api/student/study-session/finish",
        json={"node_id": SMALL, "content": "看完排序的基本概念并写了笔记"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["verdict"]["level"] == "too_short"
    assert body["verdict"]["shortfall_minutes"] > 0
    assert ss.load_sessions() == []


def test_finish_success_records_minutes_and_mastery(api):
    """正常结束：记分钟数、清 pending、回写掌握度、明天要复习。"""
    pending = _start(minutes_ago=20)
    resp = api.post(
        "/api/student/study-session/finish",
        json={"session_id": pending["id"], "content": "排序的稳定性与时间复杂度对比笔记"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True, body
    assert body["session"]["minutes"] > 0
    assert body["pending"] is None

    rows = ss.load_sessions()
    assert len(rows) == 1
    assert rows[0]["node_id"] == SMALL
    assert rows[0]["source"] == "timer"
    assert rows[0]["content_chars"] > 0, "产物字符数要如实记下，用于核对门槛"

    assert "计入" in body["message"] and "分钟" in body["message"]

    mastery = body.get("mastery") or {}
    assert mastery.get("ok") is True, f"掌握度回写失败：{mastery.get('note')}"
    assert 0 < float(mastery.get("score") or 0) <= 0.7, "学习会话不能冒充测评"
    assert ss.load_pending() is None


def test_finish_twice_is_expired_not_500(api):
    """重复结束：第二次必须是可读的「会话已失效」，不是 500，也不再入账。"""
    pending = _start(minutes_ago=20)
    payload = {"session_id": pending["id"], "content": "排序的稳定性与时间复杂度对比笔记"}
    first = api.post("/api/student/study-session/finish", json=payload)
    second = api.post("/api/student/study-session/finish", json=payload)

    assert first.json()["ok"] is True
    assert second.status_code == 200
    body = second.json()
    assert body["ok"] is False
    assert body["verdict"]["level"] == "expired"
    assert "没有正在进行的计时" in (body.get("message") or "")
    assert len(ss.load_sessions()) == 1, "重复提交不能重复入账"


def test_finish_with_wrong_session_id_does_not_record(api):
    """会话 id 对不上 → 拒绝结算，不能把时长记给别的知识点。"""
    pending = _start(minutes_ago=20)
    resp = api.post(
        "/api/student/study-session/finish",
        json={"session_id": "ses_bogus", "content": "排序的稳定性与时间复杂度对比笔记"},
    )

    body = resp.json()
    assert resp.status_code == 200
    assert body["ok"] is False
    assert body["verdict"]["level"] == "expired"
    assert ss.load_sessions() == []
    assert ss.load_pending() is not None, "对不上时不该顺手把会话清掉"
    assert pending["id"] == ss.load_pending()["id"]
