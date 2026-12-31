"""
自主规划器 — Intent → 执行步骤 DAG

根据意图自动生成可执行的步骤计划，
支持动态重规划和步骤依赖管理。
"""

from __future__ import annotations
import uuid
from typing import Any

from loguru import logger

from src.llm.client import llm_client
from src.llm.schemas import (
    ExecutionPlan,
    Intent,
    ModelProvider,
    PlanStep,
    SkillCategory,
    StepStatus,
)
from src.harness.skill_registry import skill_registry


# ═══════════════════════════════════════════
# 规划模板：action_type → 步骤链
# ═══════════════════════════════════════════

class Planner:
    """自主规划器"""

    async def create_plan(self, intent: Intent) -> ExecutionPlan:
        """
        根据意图生成执行计划

        Args:
            intent: 解析后的用户意图

        Returns:
            可执行的 ExecutionPlan
        """
        plan_id = f"plan_{uuid.uuid4().hex[:8]}"

        # 先用规则生成步骤，复杂场景用 LLM 辅助
        if intent.action_type == "other" or intent.confidence < 0.5:
            steps = await self._llm_plan(intent)
        else:
            steps = self._rule_based_plan(intent)

        # 检查所有引用的 Skill 是否存在
        for step in steps:
            if not skill_registry.get(step.skill_id):
                logger.warning(
                    f"⚠️ 计划引用了未知 Skill: {step.skill_id}"
                )

        plan = ExecutionPlan(
            plan_id=plan_id,
            intent=intent,
            steps=steps,
        )

        logger.info(
            f"📋 计划生成: {plan_id} — "
            f"{len(steps)} 个步骤, "
            f"action={intent.action_type}"
        )
        return plan

    def _rule_based_plan(self, intent: Intent) -> list[PlanStep]:
        """基于规则的规划（覆盖常见场景）

        新动作类型要在这里登记，否则它只会落进 ``_plan_default``（向用户追问），
        表现为「说了半天它一直在问我，就是不干活」。
        """
        planners = {
            "exercise_gen": self._plan_exercise_gen,
            "analytics": self._plan_analytics,
            "tutoring": self._plan_tutoring,
            "review": self._plan_review,
            "timetable_import": self._plan_timetable_import,
            "timetable_query": self._plan_timetable_query,
        }

        planner_fn = planners.get(intent.action_type, self._plan_default)
        return planner_fn(intent)

    # ═══════════════════════════════════════
    # 各场景规划逻辑
    # ═══════════════════════════════════════

    def _plan_timetable_import(self, intent: Intent) -> list[PlanStep]:
        """导入课表场景：把在学课程写进我自己的拾光课表。

        这是**学生端唯一的真实写操作**，也是整个审批门控的锚点
        （`schedule.import_courses` 自带 ``requires_approval=True``）——
        所以这条链必须真实存在，浏览器里才弹得出审批卡片。

        顺序上先读后写：读一次既是为了拿到当前学期与已有课程（导入要去重），
        也让审批卡片上的说明有据可依。
        """
        semester = str(
            intent.constraints.get("semester")
            or intent.constraints.get("term")
            or ""
        ).strip()
        where = f"（学期 {semester}）" if semester else ""

        return [
            PlanStep(
                step_id=1, action="read_courses",
                description=f"读取我在拾光课表里的课程与时间占用{where}",
                skill_id="schedule.read_courses",
                skill_category=SkillCategory.SCHEDULE,
                depends_on=[],
                expected_output="我在学的课程清单",
            ),
            PlanStep(
                step_id=2, action="import_courses",
                description=f"把我在学课程写入拾光课表{where}",
                skill_id="schedule.import_courses",
                skill_category=SkillCategory.SCHEDULE,
                depends_on=[1],
                expected_output="导入结果（新建课程 / 新建选课 / 已存在）",
            ),
        ]

    def _plan_timetable_query(self, intent: Intent) -> list[PlanStep]:
        """查看课表场景：只读，**无副作用、不需要审批**。

        与 ``_plan_timetable_import`` 的区别只在「读 / 写」——
        这里读一次课表就够，不建立关联、不改动课表内容。

        2026-09-30 新增：此前「查看我的课表」没有对应的 ``action_type``，
        只能落 ``other`` 交给 LLM 规划；LLM 不可用时就退化成「需要澄清」——
        一句最普通的话反而做不了，是明确的单点依赖。
        """
        semester = str(
            intent.constraints.get("semester")
            or intent.constraints.get("term")
            or ""
        ).strip()
        where = f"（学期 {semester}）" if semester else ""

        return [
            PlanStep(
                step_id=1, action="read_courses",
                description=f"读取我在拾光课表里的课程与时间占用{where}",
                skill_id="schedule.read_courses",
                skill_category=SkillCategory.SCHEDULE,
                depends_on=[],
                expected_output="我在学的课程清单（含时间与地点）",
            ),
        ]

    def _plan_exercise_gen(self, intent: Intent) -> list[PlanStep]:
        """出题场景"""
        topic = intent.topic or ""
        count = intent.constraints.get("count", 10)
        difficulty = intent.constraints.get("difficulty", "adaptive")

        return [
            PlanStep(
                step_id=1, action="query_kg",
                description=f"查询「{topic}」知识结构",
                skill_id="kg.query_prerequisites",
                skill_category=SkillCategory.KG,
                depends_on=[],
                expected_output="知识结构",
            ),
            PlanStep(
                step_id=2, action="gen_practice",
                description=f"生成{count}道「{topic}」自测练习（难度:{difficulty}）",
                skill_id="student.gen_practice",
                skill_category=SkillCategory.AGENT_STUDENT,
                model_provider=ModelProvider.KIMI,
                depends_on=[1],
                expected_output=f"{count}道习题",
            ),
        ]

    def _plan_analytics(self, intent: Intent) -> list[PlanStep]:
        """学情分析场景"""
        topic = intent.topic or ""
        steps = []

        sid = 0

        # Step 1: 获取数据源
        if intent.requires_external_action:
            sid += 1
            steps.append(PlanStep(
                step_id=sid,
                action="get_chaoxing_data",
                description="从超星获取作业和学情数据",
                skill_id="cx.get_assignment_stats",
                skill_category=SkillCategory.CHAOXING_READ,
                depends_on=[],
                expected_output="学情原始数据",
            ))

        # Step 2: 学情分析
        sid += 1
        deps = [sid - 1] if sid > 1 else []
        steps.append(PlanStep(
            step_id=sid,
            action="analyze_progress",
            description=f"评估我在「{topic}」上的掌握情况",
            skill_id="student.analyze_progress",
            skill_category=SkillCategory.AGENT_STUDENT,
            model_provider=ModelProvider.KIMI,
            depends_on=deps,
            expected_output="学情分析报告",
        ))

        return steps

    def _plan_tutoring(self, intent: Intent) -> list[PlanStep]:
        """辅导场景: 苏格拉底引导 + 知识图谱路径"""
        topic = intent.topic or ""

        return [
            PlanStep(
                step_id=1, action="check_prerequisites",
                description=f"检查「{topic}」的前置知识掌握情况",
                skill_id="kg.query_prerequisites",
                skill_category=SkillCategory.KG,
                depends_on=[],
                expected_output="前置知识列表",
            ),
            PlanStep(
                step_id=2, action="socratic_guide",
                description=f"对「{topic}」进行苏格拉底式引导辅导",
                skill_id="student.socratic_guide",
                skill_category=SkillCategory.AGENT_STUDENT,
                model_provider=ModelProvider.DEEPSEEK,
                depends_on=[1],
                expected_output="辅导对话",
            ),
            PlanStep(
                step_id=3, action="recommend_path",
                description=f"根据辅导结果推荐后续学习路径",
                skill_id="student.recommend_path",
                skill_category=SkillCategory.AGENT_STUDENT,
                depends_on=[2],
                expected_output="学习路径推荐",
            ),
        ]

    def _plan_review(self, intent: Intent) -> list[PlanStep]:
        """复习场景"""
        topic = intent.topic or ""

        return [
            PlanStep(
                step_id=1, action="get_learning_path",
                description=f"获取「{topic}」完整学习路径",
                skill_id="kg.query_learning_path",
                skill_category=SkillCategory.KG,
                depends_on=[],
                expected_output="学习路径",
            ),
            PlanStep(
                step_id=2, action="rag_search",
                description=f"检索「{topic}」复习资料",
                skill_id="rag.search",
                skill_category=SkillCategory.RAG,
                depends_on=[],
                expected_output="复习资料",
            ),
            PlanStep(
                step_id=3, action="generate_review_plan",
                description=f"生成「{topic}」个性化复习计划",
                skill_id="student.recommend_path",
                skill_category=SkillCategory.AGENT_STUDENT,
                model_provider=ModelProvider.KIMI,
                depends_on=[1, 2],
                expected_output="复习计划",
            ),
        ]

    def _plan_default(self, intent: Intent) -> list[PlanStep]:
        """默认场景：询问用户澄清

        2026-09-28 修（诚实性）：
        原先这里把澄清步骤的 skill_id 绑成了 ``kg.query_prerequisites`` ——
        于是「我没听懂你的意思」会真的去查知识图谱、返回一堆无关知识点，
        再被 result_validator 当成「步骤已完成」→ 整体误报「目标已达成」。
        澄清必须是**零副作用**的：改用 system.clarify，只回报「需要澄清」。
        """
        return [
            PlanStep(
                step_id=1,
                action="clarify",
                description=f"无法确定具体操作：「{intent.goal}」",
                skill_id="system.clarify",
                skill_category=SkillCategory.SYSTEM,
                depends_on=[],
                expected_output="需要用户进一步明确需求",
            ),
        ]

    # ═══════════════════════════════════════
    # LLM 辅助规划（复杂/非标准场景）
    # ═══════════════════════════════════════

    async def _llm_plan(self, intent: Intent) -> list[PlanStep]:
        """使用 LLM 生成执行计划"""
        available_skills = skill_registry.list_available()
        skills_desc = "\n".join(
            f"- {s.id}: {s.name} — {s.description}"
            for s in available_skills
        )

        messages = [
            {
                "role": "system",
                "content": (
                    "你是教学智能体的执行规划器。"
                    "根据用户意图，生成合理的执行步骤序列。"
                    "每个步骤必须从可用技能列表中选择。"
                    "输出严格JSON格式。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"用户意图: goal={intent.goal}, "
                    f"action={intent.action_type}, "
                    f"topic={intent.topic}, "
                    f"constraints={intent.constraints}\n\n"
                    f"可用技能:\n{skills_desc}\n\n"
                    f"请生成不超过5个步骤的执行计划。"
                    f"输出格式: [{{\"step_id\": 1, \"skill_id\": \"...\", "
                    f"\"description\": \"...\", \"depends_on\": []}}]"
                ),
            },
        ]

        try:
            result = await llm_client.chat_json(
                messages=messages,
                json_schema={
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step_id": {"type": "integer"},
                            "skill_id": {"type": "string"},
                            "description": {"type": "string"},
                            "depends_on": {
                                "type": "array",
                                "items": {"type": "integer"},
                            },
                        },
                        "required": ["step_id", "skill_id", "description"],
                        "additionalProperties": False,
                    },
                },
                provider=ModelProvider.DEEPSEEK,
                temperature=0.2,
            )

            steps = []
            for item in result:
                skill = skill_registry.get(item["skill_id"])
                if not skill:
                    logger.warning(f"LLM规划了未知Skill: {item['skill_id']}")
                    continue
                steps.append(PlanStep(
                    step_id=item["step_id"],
                    action=item["skill_id"],
                    description=item["description"],
                    skill_id=item["skill_id"],
                    skill_category=skill.category,
                    depends_on=item.get("depends_on", []),
                    expected_output=item.get("description", ""),
                ))

            if steps:
                return steps
        except Exception as e:
            logger.error(f"LLM规划失败: {e}")

        # 降级到默认
        return self._plan_default(intent)

    # ═══════════════════════════════════════
    # 动态重规划
    # ═══════════════════════════════════════

    async def replan(
        self,
        plan: ExecutionPlan,
        failed_step: PlanStep,
        feedback: str = "",
    ) -> ExecutionPlan:
        """
        当某步骤失败时，动态调整后续计划

        Args:
            plan: 原执行计划
            failed_step: 失败的步骤
            feedback: 失败原因或审批反馈

        Returns:
            调整后的新计划
        """
        logger.info(f"🔄 重规划: 步骤 {failed_step.step_id} 失败 — {feedback}")

        # 标记失败步骤
        failed_step.status = StepStatus.FAILED
        failed_step.error = feedback

        # 简单的重规划策略：跳过失败步骤，更新依赖
        for step in plan.steps:
            if failed_step.step_id in step.depends_on:
                step.depends_on.remove(failed_step.step_id)
                logger.info(f"  步骤 {step.step_id} 移除对 {failed_step.step_id} 的依赖")

        return plan
