"""推荐编排的测试（2026-09-21，P5+P6）。

盯住四条不可让舍的规则：

1. **三段式依据齐全** —— 规范要求「命中哪个缺口 → 匹配度 → 为什么推荐你」，
   缺哪一段都算没做到。
2. **可溯源** —— 每条推荐引用的知识点必须**真实存在于图谱**；指不回真实节点就不出。
3. **确定性** —— 同一输入两次调用结果必须一致（LLM 排序做不到这一点，所以不用它）。
4. **如实降级** —— 没有目标 / 没有缺口 / 课表读不到，都要说清楚，
   尤其要区分「课表里没有对应课」与「课表根本没读到」。
"""

from __future__ import annotations

import json

import pytest

from src.knowledge_graph.builder import kg_builder
from src.personalization import recommender as rc

COURSE = {"course_name": "算法设计与分析", "teacher": "符强", "week_day": 2, "time_slot": "7-8节"}


def all_mastered() -> dict[str, float]:
    return {n.id: 0.95 for n in kg_builder.get_all_nodes()}


def digest(payload: dict) -> str:
    # units 里不含时间戳，可直接整体比较
    return json.dumps(payload.get("units"), ensure_ascii=False, sort_keys=True)


# ═══════════════════════════════════════
# 三段式与可溯源
# ═══════════════════════════════════════


def test_three_part_evidence_is_complete():
    r = rc.build_recommendations(goal_text="数据结构期末", courses=[COURSE], max_units=3)
    assert r["units"], "应当有推荐单元"

    for row in r["units"]:
        ev = row["evidence"]
        assert set(ev) == {"缺口命中", "匹配度", "结论"}, "三段式缺段"
        assert ev["缺口命中"]["缺口知识点数"] > 0
        assert ev["缺口命中"]["缺口学时"] > 0
        assert ev["缺口命中"]["知识点明细"], "必须带节点明细才算可溯源"
        assert isinstance(ev["匹配度"]["前置是否就绪"], bool)
        assert ev["结论"], "结论不能为空"


def test_every_recommendation_points_to_real_nodes():
    r = rc.build_recommendations(goal_text="数据结构期末", courses=[COURSE])
    for row in r["units"]:
        for node in row["unit"]["nodes"]:
            assert kg_builder.get_node(node["node_id"]) is not None, (
                f"推荐引用了图谱里不存在的知识点：{node['node_id']}"
            )


def test_missing_node_detail_raises():
    """单元里没有节点明细 → 不出这条推荐（而不是出一张空卡）。"""
    unit = rc.StudyUnit(chapter="某章", nodes=[])
    with pytest.raises(rc.RecommenderError):
        rc._assert_traceable(unit)


def test_fake_node_id_raises():
    """引用了图谱里不存在的 id → 抛错（不静默放过）。"""
    unit = rc.StudyUnit(chapter="某章", nodes=[{"node_id": "no_such_node_xyz"}])
    with pytest.raises(rc.RecommenderError) as exc:
        rc._assert_traceable(unit)
    assert "不存在" in str(exc.value)


# ═══════════════════════════════════════
# 确定性
# ═══════════════════════════════════════


def test_result_is_deterministic():
    kw = dict(goal_text="数据结构期末", courses=[COURSE], mastery={})
    first = rc.build_recommendations(**kw)
    second = rc.build_recommendations(**kw)

    assert digest(first) == digest(second), "同一输入两次调用结果不一致 —— 无法断言"


def test_order_ignores_course_input_order():
    kw = dict(goal_text="数据结构期末", mastery={})
    a = rc.build_recommendations(courses=[COURSE], **kw)
    b = rc.build_recommendations(courses=[COURSE, {"course_name": "计算机网络"}], **kw)
    # 多一门无关课程不该改变单元顺序（只可能改变 course 命中）
    assert [u["unit"]["chapter"] for u in a["units"]] == [
        u["unit"]["chapter"] for u in b["units"]
    ]


# ═══════════════════════════════════════
# 课表关系
# ═══════════════════════════════════════


def test_course_relation_appears_in_conclusion():
    r = rc.build_recommendations(goal_text="数据结构期末", courses=[COURSE])
    joined = " ".join(u["evidence"]["结论"] for u in r["units"])
    assert "算法设计与分析" in joined, "映射命中的课程名应当出现在结论里"


def test_unchecked_timetable_says_so():
    """``courses=None`` 是「没读到课表」，**不能**说成「课表里没有对应课」。"""
    r = rc.build_recommendations(
        goal_text="数据结构期末", courses=None, courses_checked=False, max_units=1
    )
    assert r["courses_checked"] is False
    assert r["data_sources"]["课表"] == "未读到"
    assert any("没读到" in n for n in r["notes"])
    assert "没读到" in r["units"][0]["evidence"]["结论"]
    assert r["units"][0]["unit"]["courses_checked"] is False


def test_checked_but_empty_timetable_differs_from_unchecked():
    """课表可用但没有这门课 —— 与「没读到课表」是两回事。"""
    r = rc.build_recommendations(
        goal_text="数据结构期末", courses=[{"course_name": "计算机网络"}], max_units=1
    )
    assert r["units"][0]["unit"]["courses_checked"] is True
    assert r["units"][0]["unit"]["courses"] == []
    assert "没有直接对应" in r["units"][0]["evidence"]["结论"]


# ═══════════════════════════════════════
# 如实降级
# ═══════════════════════════════════════


def test_unknown_goal_returns_need_goal():
    r = rc.build_recommendations(goal_text="我想学做饭", courses=[COURSE])
    assert r["status"] == "need_goal"
    assert r["units"] == []
    # 断言用**完整词组**，别用跨词的片段（那样会因文案微调而假红）
    assert any("认出目标" in n for n in r["notes"]), r["notes"]


def test_no_gap_returns_honest_empty():
    """全部已掌握 → 没有缺口 → 如实说「没有可推荐的内容」，不硬造单元。"""
    r = rc.build_recommendations(
        goal_text="数据结构期末", mastery=all_mastered(), courses=[COURSE]
    )
    assert r["units"] == []
    assert r["summary"] == "没有需要推荐的内容"
    assert any("没有缺口" in n for n in r["notes"])


def test_mastery_source_is_reported():
    """掌握度用了什么，必须写出来（否则「个性化」看不出依据）。"""
    r = rc.build_recommendations(goal_text="数据结构期末", mastery={}, courses=[COURSE])
    assert r["data_sources"]["掌握度"] == "空（未提供掌握度）"

    partial = {"sort_basic": 0.9}
    r2 = rc.build_recommendations(
        goal_text="数据结构期末", mastery=partial, courses=[COURSE]
    )
    assert r2["data_sources"]["掌握度"] == "调用方传入"


# ═══════════════════════════════════════
# 方法推荐
# ═══════════════════════════════════════


def test_methods_are_explainable():
    """每条方法都要带「命中了什么」——否则等于没给依据。"""
    r = rc.build_recommendations(goal_text="数据结构期末", courses=[COURSE])
    with_methods = [u for u in r["units"] if u["methods"]]
    assert with_methods, "至少应有单元配上方法"
    for row in with_methods:
        for m in row["methods"]:
            assert m["matched"], "方法必须说明命中了哪些特征"
            assert m["reason"], "方法必须给出推荐理由"
            assert m["steps"], "方法必须带具体做法"


def test_units_and_methods_agree_on_chapter():
    """方法依据里提到的章节，必须就是它所属单元的章节（防串门）。"""
    r = rc.build_recommendations(goal_text="数据结构期末", courses=[COURSE])
    for row in r["units"]:
        chapter = row["unit"]["chapter"]
        for m in row["methods"]:
            assert chapter in m["reason"] or "标签命中" in m["reason"] or chapter in m["matched"][0]


# ═══════════════════════════════════════
# 双实现消除（2026-10-08 D1）
# ═══════════════════════════════════════


def test_student_agent_path_delegates_to_recommender():
    """`student_agent.recommend_path` 必须**只做适配**，结果与本模块逐字一致。

    背景：P5/P6 上线后，规划器的 review/tutoring 第 3 步仍走着旧的大模型散文
    实现（`student.recommend_path`），于是「界面看到的推荐」与「对话执行出来的
    推荐」是两套东西 —— 同一件事两个答案。本用例把「同源」这条纪律钉住：
    规划器路径的输出必须与 `build_recommendations` 完全一致，且不再含旧实现的
    特征键 `recommendation`。
    """
    import asyncio

    from src.agents.student_agent import StudentAgent

    direct = rc.build_recommendations(
        goal_text="数据结构期末", mastery={}, courses_checked=False
    )
    via_agent = asyncio.run(
        StudentAgent().recommend_path(
            mastered=[], target="数据结构期末", mastery={}
        )
    )
    assert digest(via_agent) == digest(direct), "规划器路径与 REST 端点不同源"
    assert "recommendation" not in via_agent, "旧的大模型散文键又回来了"
    assert via_agent["units"], "应当产出单元"
    assert set(via_agent["units"][0]["evidence"]) == {"缺口命中", "匹配度", "结论"}


def test_recommend_path_without_llm_is_deterministic():
    """不传 mastery 时走「回写掌握度」，但同一进程内两次调用仍然一致（不调模型）。"""
    import asyncio

    from src.agents.student_agent import StudentAgent

    a = asyncio.run(StudentAgent().recommend_path(mastered=[], target="我要复习动态规划"))
    b = asyncio.run(StudentAgent().recommend_path(mastered=[], target="我要复习动态规划"))
    assert digest(a) == digest(b)
