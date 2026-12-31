"""D2/D1 验证测试 — DataFlow Bus 步骤间数据注入 + Skill 统一注册

任务书 v4.0 T1 验证标准：
1. 构造 3 步计划，断言 step2 发给 LLM 的 prompt 中包含 step1 的输出文本
2. 所有内置 Skill 经 SkillRegistry.handler 真实挂载（D1 回归锁）

测试全程 mock LLM（零成本、离线可重复），KG 使用真实本地图谱。

> 2026-10-24 恢复说明：原文件在磁盘事故中损坏为"语句级交错"（多版本行级穿插），
> 无法机械还原，只能按 `src/harness/dataflow.py` 的既有行为与上述验证标准重建。
> 断言口径与原文一致：上游注入、只注入直接上游、内置技能都挂上了执行体。
"""

from __future__ import annotations

import pytest

from src.harness.dataflow import DataFlowBus
from src.llm.schemas import ExecutionPlan, Intent, PlanStep, SkillCategory


class _StubIntentParser:
    async def parse(self, user_input, user_role):
        return Intent(
            goal=f"处理「{user_input}」", action_type="lesson_prep", topic="动态规划"
        )


class _StubPlanner:
    """返回固定计划；replan 记录调用（本文件不涉及拒绝路径）"""

    def __init__(self, plan: ExecutionPlan):
        self._plan = plan
        self.replan_calls: list[tuple[int, str]] = []

    async def create_plan(self, intent):
        return self._plan

    async def replan(self, plan, failed_step, feedback=""):
        self.replan_calls.append((failed_step.step_id, feedback))
        return plan


def _three_step_plan() -> ExecutionPlan:
    """3 步计划：KG 查询 → 苏格拉底讲解 → 生成习题（学生端技能链）"""
    intent = Intent(
        goal="讲解并练习「动态规划」",
        action_type="study",
        topic="动态规划",
    )
    steps = [
        PlanStep(
            step_id=1,
            action="query_prerequisites",
            description="查询「动态规划」的前置知识点",
            skill_id="kg.query_prerequisites",
            skill_category=SkillCategory.KG,
            depends_on=[],
            expected_output="前置知识点列表",
        ),
        PlanStep(
            step_id=2,
            action="socratic_guide",
            description="对「动态规划」做苏格拉底式讲解",
            skill_id="student.socratic_guide",
            skill_category=SkillCategory.AGENT_STUDENT,
            depends_on=[1],
            expected_output="讲解文本",
        ),
        PlanStep(
            step_id=3,
            action="generate_exercises",
            description="生成「动态规划」配套习题",
            skill_id="student.gen_practice",
            skill_category=SkillCategory.AGENT_STUDENT,
            depends_on=[2],
            expected_output="习题集",
        ),
    ]
    return ExecutionPlan(plan_id="plan_test_dataflow", intent=intent, steps=steps)


def test_step2_prompt_contains_step1_output():
    """step2 的 prompt 必须带上 step1 的输出（D2 的核心命题）。"""
    plan = _three_step_plan()
    bus = DataFlowBus()
    bus.register_plan(plan)

    bus.record(1, [{"id": "recursion", "name": "递归与分治", "difficulty": 3}])

    context = bus.build_context(plan.steps[1], plan.intent)
    text = context.format_for_prompt()

    assert "递归与分治" in text, f"上游输出没有进 prompt：{text!r}"
    assert context.topic == "动态规划"


def test_dataflow_bus_direct_upstream_only():
    """step3 只依赖 step2 → 上下文里不得出现 step1 的输出。"""
    plan = _three_step_plan()
    bus = DataFlowBus()
    bus.register_plan(plan)

    bus.record(1, [{"name": "递归与分治"}])
    bus.record(2, {"plan": "教案正文：状态转移方程"})

    context = bus.build_context(plan.steps[2], plan.intent)
    text = context.format_for_prompt()

    assert "状态转移方程" in text
    assert "递归与分治" not in text, "非直接上游的输出被注入了"


def test_all_builtin_skills_have_handlers():
    """内置技能必须都挂上执行体 —— 否则执行时只会返回 not_implemented。"""
    from src.harness.builtin_handlers import BUILTIN_HANDLERS
    from src.harness.skill_registry import skill_registry

    skills = skill_registry.list_all()
    missing = [
        skill.id for skill in skills
        if skill.id in BUILTIN_HANDLERS and skill.handler is None
    ]
    assert not missing, f"这些内置技能没挂上执行体：{missing}"

    # 反向：handler 表里的孤儿只能是**已下线**的教师/超星写技能（2026-09-14 收口）。
    # 出现别的孤儿说明「有执行体没人调」，属于漂移。
    retired_prefixes = ("teacher.",)
    retired_exact = {
        "cx.get_students",
        "cx.upload_content",
        "cx.publish_assignment",
        "cx.post_announcement",
    }
    known = {s.id for s in skills}
    stray = sorted(
        key
        for key in set(BUILTIN_HANDLERS) - known
        if not key.startswith(retired_prefixes) and key not in retired_exact
    )
    assert stray == [], f"这些 handler 既没有对应技能、也不属已下线能力：{stray}"


@pytest.mark.parametrize("step_id", [1, 2, 3])
def test_bus_stores_outputs_by_step_id(step_id: int):
    """输出按 step_id 存取；``register_plan`` 会清空上一轮。"""
    plan = _three_step_plan()
    bus = DataFlowBus()
    bus.register_plan(plan)
    bus.record(step_id, {"ok": step_id})
    assert bus.get(step_id) == {"ok": step_id}

    bus.register_plan(plan)  # 新的一轮
    assert bus.get(step_id) is None
