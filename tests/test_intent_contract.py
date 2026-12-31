"""意图解析与规划的契约测试（2026-09-23，P7）。

这一组测试的存在理由，来自 P7 勘察时发现的**真实故障**：

  1. ``action_type`` 清单散落在**三处**、各写一遍 —— 于是漂移了：
     * ``data/prompts/intent_parsing.txt``（提示词）列了 7 类，含教师端的
       ``lesson_prep``（备课）与 ``platform_operation``（发通知到超星）；
     * ``INTENT_SCHEMA`` 的 enum 只允许 5 类，**不含**上面两个；
     * ``Intent.action_type`` 的字段描述写着 ``lesson_prep``。
     后果：LLM 照提示词返回 ``lesson_prep`` → 违反 schema；
     而「把我的课表导入课表系统」在**三处都不存在** → 只能落成 ``other``
     → 规划器没有对应分支 → 永远弹不出审批卡片。

  2. ``Planner.create_plan`` 对未注册的 ``skill_id`` 只 ``logger.warning`` 就放行
     （**静默**）—— 计划看上去完全正常，直到执行时才炸「找不到技能」。

所以这里守四件事：清单一致、无教师端残留、占位符齐全、计划只引用真实技能。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.config import settings
from src.harness.intent_parser import match_intent_rule
from src.harness.planner import Planner
from src.harness.skill_registry import skill_registry
from src.llm.schemas import ACTION_TYPES, Intent

#: 提示词已从 data/prompts/ 的独立文件改为**模块内置**（2026-10-24 之后的实现）。
#: 内置不等于「没有单一来源」：它由 ``ACTION_TYPES`` 渲染，下面几条断言锁这件事。
PROMPT_SOURCE = "src.harness.intent_parser::_LLM_SYSTEM_PROMPT"

#: 教师端时代的**具体产物** —— 纯学生端项目里不该再有它们。
#: 刻意用具体词而不是泛词（如单独的「教师」二字），避免把
#: 「这是学生端、没有教师视角」这类正当表述误判为残留。
TEACHER_LEFTOVERS = (
    "lesson_prep",
    "platform_operation",
    "student_name",
    "组卷",
    "发布作业",
    "发通知到超星",
    "上传内容",
)


@pytest.fixture(scope="module")
def prompt_text() -> str:
    """提示词正文。取自被测模块本身 —— 断言的就是**发给 LLM 的那一份**。"""
    from src.harness.intent_parser import _LLM_SYSTEM_PROMPT

    return _LLM_SYSTEM_PROMPT


def _listed_action_types(prompt_text: str) -> set[str]:
    """从提示词的「### action_type 分类」段落里抽出 ``- xxx:`` 形式的条目。"""
    section = prompt_text.split("### action_type 分类", 1)[1].split("###", 1)[0]
    return set(re.findall(r"^-\s*([a-z_]+)\s*[:：]", section, re.M))


# ═══════════════════════════════════════
# 1. 清单一致性（本次故障的根因）
# ═══════════════════════════════════════


def test_prompt_lists_exactly_the_known_action_types(prompt_text):
    """提示词列的动作类型必须与 ``ACTION_TYPES`` **完全一致**。

    多一个 → LLM 可能返回 schema 不允许的值；少一个 → 那类说法无处可去。
    两个方向都是故障，所以断言相等而不是包含。
    """
    listed = _listed_action_types(prompt_text)

    assert listed == set(ACTION_TYPES), (
        f"提示词与 ACTION_TYPES 不一致："
        f"提示词多出 {sorted(listed - set(ACTION_TYPES))}、"
        f"缺少 {sorted(set(ACTION_TYPES) - listed)}"
    )


def test_output_template_lists_same_action_types(prompt_text):
    """输出模板里的取值列表也必须一致（它是同一个文件里的第二份清单）。"""
    line = next(
        (ln for ln in prompt_text.splitlines() if '"action_type"' in ln), ""
    )
    # 只取**值**部分（形如 "a|b|c"），字段名本身不是取值
    match = re.search(r'"action_type"\s*:\s*"([^"]+)"', line)
    listed = {w.strip() for w in (match.group(1) if match else "").split("|") if w.strip()}

    assert listed == set(ACTION_TYPES), (
        f"输出模板与 ACTION_TYPES 不一致："
        f"模板多 {sorted(listed - set(ACTION_TYPES))}、"
        f"缺 {sorted(set(ACTION_TYPES) - listed)}：{line.strip()}"
    )


def test_prompt_is_rendered_from_the_single_source():
    """提示词的清单必须来自 ``ACTION_TYPES`` 渲染，不许手抄第二份。

    这条替换掉原「JSON Schema 的 enum 来自 ACTION_TYPES」：意图解析改成
    确定性规则为主之后不再有 INTENT_SCHEMA，清单的落点只剩提示词一处，
    而提示词正是 LLM 唯一看到的东西 —— 它漂了没人能兜。
    """
    from src.harness import intent_parser as ip

    assert set(ip._ACTION_TYPE_HINTS) == set(ACTION_TYPES), (
        "说明表与 ACTION_TYPES 不一致："
        f"多出 {sorted(set(ip._ACTION_TYPE_HINTS) - set(ACTION_TYPES))}、"
        f"缺少 {sorted(set(ACTION_TYPES) - set(ip._ACTION_TYPE_HINTS))}"
    )
    # 渲染结果里每个类型都必须真的出现（渲染成空列表也能通过上面的断言）
    missing = [a for a in ACTION_TYPES if a not in ip._LLM_SYSTEM_PROMPT]
    assert not missing, f"提示词没有渲染出这些类型：{missing}"


def test_default_prompt_covers_all_action_types():
    """兜底提示词也要覆盖全部动作类型（文件丢失时就靠它）。"""
    from src.harness.intent_parser import IntentParser

    from src.harness.intent_parser import _LLM_SYSTEM_PROMPT

    default = _LLM_SYSTEM_PROMPT
    missing = [a for a in ACTION_TYPES if a not in default]

    assert not missing, f"兜底提示词缺少动作类型：{missing}"


# ═══════════════════════════════════════
# 2. 学生端口径 / 占位符
# ═══════════════════════════════════════


@pytest.mark.parametrize("word", TEACHER_LEFTOVERS)
def test_prompt_has_no_teacher_side_leftovers(prompt_text, word):
    """纯学生端：提示词里不该再有教师端的具体产物。"""
    assert word not in prompt_text, f"提示词里仍有教师端残留：{word}"


def test_user_input_is_passed_separately_not_placeholder_rendered(prompt_text):
    """用户输入靠**独立消息**传入，不做模板占位符替换。

    原断言要求提示词里含 ``{{user_input}}`` / ``{{user_role}}``：那套是「一条模板
    + replace」。现在的调用是 system 提示词 + user 消息两条分开传（见
    ``IntentParser._parse_with_llm``），占位符已经不存在了。

    这条守的是替换失效的同一个风险，只是换了形态：只要提示词里出现了未被替换的
    ``{{...}}`` 占位符，学生那句话就永远进不去 —— 所以断言「不该有占位符」。
    """
    leftovers = re.findall(r"\{\{[a-z_]+\}\}", prompt_text)
    assert not leftovers, f"提示词里残留未替换的占位符：{leftovers}"


# ═══════════════════════════════════════
# 3. 规划：只引用真实技能 + 审批锚点存在
# ═══════════════════════════════════════


@pytest.mark.parametrize("action_type", [a for a in ACTION_TYPES if a != "other"])
def test_rule_based_plan_only_uses_registered_skills(action_type):
    """计划引用的技能必须真实存在。

    ``create_plan`` 对未知 ``skill_id`` 只 warning 就放行 —— 计划看起来完全正常，
    直到执行才报「找不到技能」。这条把问题提前到测试里，而不是留到演示现场。
    """
    intent = Intent(
        goal="测试目标", action_type=action_type, topic="动态规划", confidence=0.9
    )
    steps = Planner()._rule_based_plan(intent)

    assert steps, f"{action_type} 没有产出任何步骤"
    missing = [s.skill_id for s in steps if not skill_registry.get(s.skill_id)]
    assert not missing, f"{action_type} 的计划引用了未注册的技能：{missing}"


def test_timetable_import_plan_hits_the_approval_anchor():
    """导入课表的计划必须真实包含审批锚点，且**先读后写**。

    这条链就是 P7 要恢复的东西：它不存在，浏览器里永远弹不出审批卡片。
    """
    intent = Intent(goal="把我的课表导入", action_type="timetable_import", confidence=0.95)
    steps = Planner()._rule_based_plan(intent)

    ids = [s.skill_id for s in steps]
    assert "schedule.import_courses" in ids, f"计划里没有审批锚点：{ids}"
    assert "schedule.read_courses" in ids, f"计划里没有读步骤：{ids}"
    assert ids.index("schedule.read_courses") < ids.index("schedule.import_courses"), (
        "应当先读后写 —— 读到的现状是导入去重的依据"
    )


def test_approval_anchor_skill_carries_the_marker():
    """光有计划不够：那个技能必须自带 ``requires_approval``。

    审批判定 = ``技能自带 requires_approval`` or ``CHAOXING_WRITE`` 分类。
    标记丢了 → 写操作会被直接执行，卡片永远不会出现。
    """
    skill = skill_registry.get("schedule.import_courses")

    assert skill is not None, "审批锚点技能不存在"
    assert skill.requires_approval is True, "审批锚点技能丢了 requires_approval 标记"


def test_import_step_depends_on_read_step():
    """写步骤必须依赖读步骤 —— 否则两者会被并发执行，读到的现状可能是旧的。"""
    intent = Intent(goal="导入课表", action_type="timetable_import", confidence=0.95)
    steps = Planner()._rule_based_plan(intent)
    by_id = {s.step_id: s for s in steps}

    import_step = next(s for s in steps if s.skill_id == "schedule.import_courses")
    read_step = next(s for s in steps if s.skill_id == "schedule.read_courses")

    assert read_step.step_id in import_step.depends_on
    assert by_id[read_step.step_id].depends_on == []


# ═══════════════════════════════════════
# 6. 确定性规则的优先级（2026-09-30 新增）
#
# ``INTENT_RULES`` 此前**没有任何测试守护**。而 match 用的是子串匹配，
# 一旦新增规则插错位置，「导入我的课表」这类**写操作**会被「我的课表」
# 抢走、判成只读的 ``timetable_query`` —— 审批门控就被静默绕过了。
# ═══════════════════════════════════════

#: 必须命中**写操作**的说法：带审批门控，不得被降级成读。
IMPORT_PHRASES = (
    "导入课表", "导入我的课表", "写进我的课表", "同步课表", "把课表导入",
)

#: 必须命中**读操作**的说法：不能退化去走 LLM（LLM 不可用时会变成「需要澄清」）。
QUERY_PHRASES = (
    "查看我的课表", "我的课表", "今天有什么课", "这周课表",
)


@pytest.mark.parametrize("text", IMPORT_PHRASES)
def test_write_phrases_stay_as_import(text):
    """写操作不得被读操作规则抢走 —— 否则审批门控被绕过。"""
    hit = match_intent_rule(text)
    assert hit is not None, f"「{text}」没有命中任何确定性规则"
    assert hit[0] == "timetable_import", (
        f"「{text}」被判成 {hit[0]}；写操作必须走 timetable_import"
    )


@pytest.mark.parametrize("text", QUERY_PHRASES)
def test_read_phrases_hit_query_rule(text):
    """查看课表这类说法要有确定答案，不依赖 LLM 是否可用。"""
    hit = match_intent_rule(text)
    assert hit is not None, f"「{text}」没命中规则，会退化成「需要澄清」"
    assert hit[0] == "timetable_query", f"「{text}」被判成 {hit[0]}"


def test_query_intent_needs_no_approval():
    """查看课表是只读，意图侧不得标记为需要审批。"""
    import asyncio

    from src.harness.intent_parser import IntentParser

    intent = asyncio.run(IntentParser().parse("查看我的课表"))
    assert intent.action_type == "timetable_query"
    # 审批标记不在意图层：审批由 harness/approval_gate 按**技能**的
    # requires_approval 判定（见该模块注释：步骤级标记表示「要审批」，
    # 意图层只表达「是否需要动外部系统」）。所以这里锁的是后者。
    assert intent.requires_external_action is False


def test_query_plan_is_read_only():
    """查看课表的计划必须只含只读技能，且不触发审批。"""
    intent = Intent(goal="查看我的课表", action_type="timetable_query", confidence=0.9)
    steps = Planner()._rule_based_plan(intent)

    assert [s.skill_id for s in steps] == ["schedule.read_courses"]
    assert all(s.requires_approval is False for s in steps)
