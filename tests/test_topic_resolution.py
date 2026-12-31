"""知识点解析回归（D7 / D12）。

缺陷 D7：``resolve_kg_node_id`` 在 topic 为空时**硬编码兜底到 "dp"（动态规划）**，
而意图解析的确定性规则分支原本不产出 topic —— 于是自由文本入口
（``/api/harness/execute``）里「帮我出几道快速排序的练习题」会**静默**按动态规划
查询前置知识并注入出题 prompt。属「静默错了，而不是报错」那一类。

修复分三层，本文件逐层锁死：

  ① 意图层 —— ``extract_topic`` 确定性地从输入抽知识点（离线、可复现、不猜）
  ② 图谱层 —— ``resolve_kg_node_id("")`` 如实返回空，不再伪造 "dp"
  ③ 规划层 —— 缺知识点的 ``exercise_gen`` / ``tutoring`` 改走 ``system.clarify`` 追问

> 2026-10-24 恢复说明：原文件在磁盘事故中损坏为"语句级交错"，无法机械还原。
> 本文件按原文保留的用例名与参数表重建（含 D12 简称表与单字边界白名单），
> 断言口径与原文一致。
"""

from __future__ import annotations

import pytest

from src.harness.builtin_handlers import resolve_kg_node_id
from src.harness.intent_parser import (
    IntentParser,
    extract_exercise_count,
    extract_topic,
    match_intent_rule,
)

# ═══════════════════════════════════════
# ① 意图层：知识点抽取
# ═══════════════════════════════════════


@pytest.mark.parametrize(
    "text,expected",
    [
        # 单字简称（靠左右邻字白名单判边界）
        ("帮我出几道图的题", "图的基本概念"),
        ("出几道关于图的题", "图的基本概念"),
        ("帮我出五个图问题", "图的基本概念"),
        ("讲一下树的遍历", "树的基本概念"),
        ("来几道排序的题", "排序的基本概念"),
        # 多字简称 / 别名
        ("帮我出几道快速排序的练习题", "交换排序"),
        ("出几道B树的题", "B树与B+树"),
        ("出几道哈希表的题", "哈希表(散列表)"),
        ("出几道二叉树的题", "二叉树"),
        # 引号包住的知识点也算命中
        ("帮我出三道关于“图”的练习题", "图的基本概念"),
    ],
)
def test_extract_topic_hits(text: str, expected: str):
    """用户说了知识点（含简称）→ 翻成图谱节点名（可见、可复现、不花额度）。"""
    assert extract_topic(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "客栈",            # 「栈」左邻「客」
        "栈是什么",         # 「栈」右邻「是」
        "图书馆在哪里",      # 「图」右邻「书」
        "出几道图论的题",    # 「图」右邻「论」
        "导入我的课表",      # 写操作，无知识点
        "我的学情怎么样",
    ],
)
def test_extract_topic_misses_are_none(text: str):
    """零命中必须返回 None —— **不猜**。上游据此走澄清，而不是伪造主题。"""
    assert extract_topic(text) is None


def test_extract_topic_longest_match_wins():
    """「二叉树遍历」不该被「二叉树」抢走。"""
    assert extract_topic("讲讲二叉树遍历") == "二叉树遍历"


def test_topic_alias_boundary_guard_is_two_sided():
    """边界判断必须双侧生效：只判一侧会让「客栈」或「图论」漏进来。"""
    assert extract_topic("栈") == "栈"          # 独占一句 = 边界
    assert extract_topic("客栈") is None
    assert extract_topic("图论") is None


# ═══════════════════════════════════════
# ② 图谱层：不伪造 "dp"
# ═══════════════════════════════════════


def test_resolve_kg_node_id_empty_no_longer_fakes_dp():
    """D7 的核心断言：空 topic 返回空串，不再回落 "dp"。"""
    assert resolve_kg_node_id("") == ""
    assert resolve_kg_node_id("   ") == ""


def test_resolve_kg_node_id_normal_paths_still_work():
    """正常路径不受修复影响：id 精确命中、名称命中。"""
    assert resolve_kg_node_id("dp") == "dp"
    assert resolve_kg_node_id("动态规划") == "dp"
    assert resolve_kg_node_id("图的基本概念") == "graph_basic"


def test_resolve_kg_node_id_unknown_topic_kept_verbatim():
    """解析不出就按原文返回 —— 让下游「查不到」是可见的，而不是被替换成别的。"""
    assert resolve_kg_node_id("量子退火") == "量子退火"


def test_resolve_kg_node_id_still_verbatim_for_shorthands():
    """简称的翻译发生在**意图层**，图谱层的「解析不出按原文返回」契约不变。"""
    assert resolve_kg_node_id("快速排序") == "快速排序"


# ═══════════════════════════════════════
# ③ 意图规则与数量抽取
# ═══════════════════════════════════════


def test_match_intent_rule_order_unchanged():
    """写操作规则必须排在查询之前 —— 否则「导入课表」会被判成查询，审批永不触发。"""
    assert match_intent_rule("导入我的课表")[0] == "timetable_import"
    assert match_intent_rule("我的课表")[0] == "timetable_query"
    assert match_intent_rule("帮我出几道图的题")[0] == "exercise_gen"
    assert match_intent_rule("我的学情怎么样")[0] == "analytics"
    assert match_intent_rule("我要复习图")[0] == "review"
    assert match_intent_rule("讲一下树的遍历")[0] == "tutoring"
    assert match_intent_rule("今天天气不错") is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("帮我出五个图问题", 5),
        ("出三道题", 3),
        ("帮我出5道图的题", 5),
        ("出几道图的题", 3),     # 「几」取默认
        ("讲一下树的遍历", 3),    # 不该把「一下」当数量
    ],
)
def test_extract_exercise_count(text: str, expected: int):
    assert extract_exercise_count(text) == expected


def test_exercise_count_pattern_does_not_over_capture():
    """「十道」不该被当成「一道」，也不该把无关的量词当数量。"""
    assert extract_exercise_count("出十道题") == 10
    assert extract_exercise_count("随便出点题") == 3


# ═══════════════════════════════════════
# ④ 规划层：缺知识点走澄清
# ═══════════════════════════════════════


async def _plan_of(text: str):
    from src.harness.planner import Planner

    intent = await IntentParser().parse(text)
    return intent, await Planner().create_plan(intent)


async def test_exercise_gen_without_topic_clarifies():
    """「出几道题」没说知识点 → 走 system.clarify，不猜一个主题硬出。"""
    intent, plan = await _plan_of("帮我出几道题")
    assert intent.clarification_needed is True
    assert plan.steps[0].skill_id == "system.clarify"


async def test_tutoring_without_topic_clarifies():
    intent, plan = await _plan_of("给我讲讲")
    assert intent.clarification_needed is True
    assert plan.steps[0].skill_id == "system.clarify"


async def test_exercise_gen_with_topic_plans_normally():
    intent, plan = await _plan_of("帮我出几道快速排序的练习题")
    assert intent.action_type == "exercise_gen"
    assert intent.topic == "交换排序"
    assert plan.steps[0].skill_id != "system.clarify"


async def test_review_and_analytics_do_not_require_topic():
    """复习与学情分析不强制知识点 —— 它们可以按整句目标推进。"""
    _, review_plan = await _plan_of("我要复习图")
    assert review_plan.steps[0].skill_id != "system.clarify"

    _, analytics_plan = await _plan_of("我的学情怎么样")
    assert analytics_plan.steps[0].skill_id != "system.clarify"


async def test_deterministic_branch_full_chain_no_llm(monkeypatch):
    """确定性分支全程不得调大模型（零额度、可复现）。"""
    from src.llm import client as llm_module

    called: list[str] = []

    async def _boom(*args, **kwargs):
        called.append("llm")
        raise AssertionError("确定性分支不该调大模型")

    monkeypatch.setattr(llm_module.llm_client, "chat", _boom)
    monkeypatch.setattr(llm_module.llm_client, "chat_json", _boom)

    _, plan = await _plan_of("帮我出几道快速排序的练习题")
    assert called == [], f"确定性分支调用了大模型：{called}"
    assert plan.steps, "计划不应为空"
