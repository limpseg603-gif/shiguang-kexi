"""RAG 技能的「真实性」测试（2026-10-08 D2）。

背景：`rag.search` / `rag.search_by_chapter` 曾挂着 `rag_placeholder`，返回
`{"status": "placeholder", "message": "RAG引擎将在Phase 3完整实现"}` —— 但项目
**早已有真实 RAG**（`src/rag/` + `/api/rag/search`）。更严重的是规划器的复习
计划**第 2 步就路由到 `rag.search`**：学生对着一份「计划都跑完了」的报告，
其实一条资料都没检索过。

本文件盯住三条：
1. **不再有 placeholder / not_implemented 返回** —— 任何技能被挂上就必须真跑。
2. **空结果如实回报** —— 没命中就说没命中，并区分「库是空的」与「库有货但不匹配」。
3. **能力边界不吹** —— `orchestrator.rag_search` 不得再声称「将在 Phase 实现」。
"""

from __future__ import annotations

import asyncio

import pytest

from src.harness import builtin_handlers as bh
from src.harness.dataflow import StepContext
from src.llm.schemas import Intent, PlanStep, SkillCategory

#: 本次改造涉及的全部技能 —— 有任何一条回到占位都算回归
REAL_RAG_SKILLS = ("rag.search", "rag.search_by_chapter", "orchestrator.rag_search")


def _step(skill_id: str, category: SkillCategory = SkillCategory.RAG) -> PlanStep:
    return PlanStep(
        step_id=1,
        action="rag_search",
        description="检索复习资料",
        skill_id=skill_id,
        skill_category=category,
        depends_on=[],
        expected_output="复习资料",
    )


def _context(skill_id: str, topic: str = "动态规划", **constraints) -> StepContext:
    step = _step(skill_id)
    intent = Intent(
        goal=f"复习{topic}",
        action_type="review",
        topic=topic,
        constraints=constraints,
    )
    return StepContext(step=step, intent=intent)


def _run(skill_id: str, topic: str = "动态规划", **constraints):
    fn = bh.BUILTIN_HANDLERS[skill_id]
    return asyncio.run(fn(_step(skill_id), _context(skill_id, topic, **constraints)))


# ═══════════════════════════════════════
# 1. 挂载点必须是真的
# ═══════════════════════════════════════


def test_handlers_are_not_placeholders():
    """三条技能都必须挂到 dunder 名字的真实函数上，而不是占位。"""
    for skill_id in REAL_RAG_SKILLS:
        fn = bh.BUILTIN_HANDLERS[skill_id]
        assert fn.__name__ != "rag_placeholder", f"{skill_id} 又挂回占位了"


@pytest.mark.parametrize("skill_id", REAL_RAG_SKILLS)
def test_no_placeholder_status_anywhere(skill_id):
    """返回体里不得出现 placeholder / not_implemented 这类「假装在做」的状态。"""
    out = _run(skill_id)
    assert isinstance(out, dict)
    assert out.get("status") not in {"placeholder", "not_implemented"}, out


# ═══════════════════════════════════════
# 2. 真实检索 + 如实降级
# ═══════════════════════════════════════


def test_rag_search_returns_real_documents():
    out = _run("rag.search")
    assert out["status"] in {"ok", "empty"}
    assert out["query"], "查询词要如实回传"
    assert "stats" in out, "要带库内文档数，便于区分「库空」与「没命中」"
    if out["status"] == "ok":
        assert out["result_count"] == len(out["results"]) > 0
        first = out["results"][0]
        assert first.get("content"), "命中的片段不能是空的"
        assert "distance" in first, "必须带相似度，便于调用方判断可信度"


def test_empty_retrieval_is_reported_honestly(monkeypatch):
    """检索为空时必须说清原因，不许伪装成「已完成检索」。"""
    from src.rag.retriever import retriever

    monkeypatch.setattr(retriever, "search", lambda *a, **k: [])
    out = _run("rag.search")
    assert out["status"] == "empty"
    assert out["results"] == []
    assert out.get("message"), "空结果必须给出可读原因"


def test_chapter_filter_is_not_faked():
    """没传 chapter 就不能自称「按章节检索过了」。"""
    out = _run("rag.search_by_chapter")  # 不传 chapter
    assert out["chapter_filter"] is None
    assert out["status"] in {"ok", "empty"}


def test_degraded_embedding_mode_is_surfaced():
    """当前向量库可能跑在「离线哈希嵌入」降级模式下 —— 该模式下相似度区分度低。

    这条不是断言「一定降级」，而是断言**库的状态可被查询到**：
    调用方只有拿到 stats 才知道结果该信几分。
    """
    out = _run("rag.search")
    stats = out.get("stats") or {}
    assert "total_documents" in stats


# ═══════════════════════════════════════
# 3. 能力边界：不吹
# ═══════════════════════════════════════


def test_orchestrator_no_longer_claims_future_work():
    out = _run("orchestrator.rag_search")
    msg = out.get("message") or ""
    assert "阶段实现" not in msg, "过期文案又回来了"
    assert out.get("mode"), "要显式声明当前是哪种检索模式"
