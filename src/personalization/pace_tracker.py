"""
学习节奏追踪器 — 课程进度桥接 + 主动督促

课程侧有：教学大纲（每周学什么）—— 来自课程属性或知识图谱章节序
学生侧有：行为数据（学到哪了、掌握度、作业完成）
中间层：对比差距 → 生成督促 → 建议追赶方案

2026-09-18：措辞与标识符由「教师」改为「课程」。缘由是产品收口为学生端后
「教师」不再是系统内的角色；而「每周教什么」这个信息本身仍然存在（只是
载体变成课程大纲/图谱章节），故保留能力、改其称谓。
"""

from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from loguru import logger

from src.llm.client import llm_client, ModelProvider


@dataclass
class CoursePace:
    """课程教学节奏（某周教什么）"""
    week: int
    topic: str
    knowledge_points: list[str] = field(default_factory=list)
    assignments: list[str] = field(default_factory=list)


@dataclass  
class StudentPace:
    """学生学习节奏"""
    last_active_topic: str = ""
    last_active_date: str = ""
    completed_assignments: int = 0
    total_assignments: int = 0
    avg_score: float = 0.0
    hours_this_week: float = 0.0
    days_since_last_activity: int = 0


@dataclass
class PaceReport:
    """节奏分析报告"""
    course_week: int
    student_effective_week: int
    gap_weeks: int
    is_on_track: bool
    urgency_level: str  # "on_track" | "warning" | "critical"
    message: str
    catch_up_plan: list[str] = field(default_factory=list)
    motivation: str = ""


class PaceTracker:
    """学习节奏追踪器"""

    def __init__(self):
        self._course_schedule: list[CoursePace] = []

    # ═══════════════════════════════════════
    # 课程大纲注册
    # ═══════════════════════════════════════

    def set_course_schedule(
        self, schedule: list[dict]
    ):
        """
        注册课程教学大纲

        Args:
            schedule: [
                {"week": 1, "topic": "绪论", "points": ["intro_ds", "complexity_time"]},
                ...
            ]
        """
        self._course_schedule = [
            CoursePace(
                week=s["week"],
                topic=s["topic"],
                knowledge_points=s.get("points", []),
                assignments=s.get("assignments", []),
            )
            for s in schedule
        ]
        logger.info(f"📋 课程大纲已注册: {len(self._course_schedule)} 周")

    def get_course_topic(self, week: int) -> Optional[CoursePace]:
        """获取课程在某周的教学内容"""
        for t in self._course_schedule:
            if t.week == week:
                return t
        return None

    # ═══════════════════════════════════════
    # 节奏对比
    # ═══════════════════════════════════════

    def check_pace(
        self,
        course_week: int,
        student_mastery: dict[str, float],
        student_activity: StudentPace,
    ) -> PaceReport:
        """
        对比师生节奏

        Args:
            course_week: 课程当前周
            student_mastery: 学生知识点掌握度
            student_activity: 学生行为数据

        Returns:
            PaceReport
        """
        # 估算学生有效学习周
        total_points = sum(
            len(t.knowledge_points) for t in self._course_schedule
            if t.week <= course_week
        )
        mastered_count = sum(
            1 for kp, v in student_mastery.items()
            if v >= 0.7
        )
        student_week = max(
            1, int(mastered_count / max(total_points, 1) * course_week)
        )
        gap = course_week - student_week

        # 判断状态
        if gap <= 0:
            urgency = "on_track"
            message = "紧跟课程节奏，继续保持！"
        elif gap <= 2:
            urgency = "warning"
            message = f"落后 {gap} 周，需要适当加快进度"
        else:
            urgency = "critical"
            message = f"严重落后 {gap} 周，必须立即制定追赶计划"

        # 生成追赶方案
        catch_up = self._generate_catch_up(course_week, student_week, student_mastery)

        # 生成激励
        motivation = self._generate_motivation(urgency, gap, student_activity)

        return PaceReport(
            course_week=course_week,
            student_effective_week=student_week,
            gap_weeks=gap,
            is_on_track=(urgency == "on_track"),
            urgency_level=urgency,
            message=message,
            catch_up_plan=catch_up,
            motivation=motivation,
        )

    def _generate_catch_up(
        self,
        course_week: int,
        student_week: int,
        mastery: dict[str, float],
    ) -> list[str]:
        """生成追赶计划"""
        plan = []
        missed_weeks = range(student_week + 1, course_week + 1)

        for w in missed_weeks:
            topic = self.get_course_topic(w)
            if topic:
                unlearned = [
                    kp for kp in topic.knowledge_points
                    if mastery.get(kp, 0) < 0.7
                ]
                if unlearned:
                    plan.append(
                        f"第{w}周「{topic.topic}」: "
                        f"补学 {', '.join(unlearned[:3])}"
                    )

        if not plan:
            plan.append("建议通过快速复习已学内容巩固基础")
        return plan[:5]

    @staticmethod
    def _generate_motivation(
        urgency: str, gap: int, activity: StudentPace
    ) -> str:
        """生成个性化激励语"""
        # 2026-09-21（P4-6）：原文案有三处越界，一并改掉 ——
        #   ① 「老师相信你可以的！」是**教师口吻**（P1 清教师侧时漏掉的一处）；
        #   ② 硬编码了学科（「数据结构会成为你的强项」）；
        #   ③ 硬编码了职业（「每一位优秀的程序员」）。
        # 三条都属于「口径 = 契约」的违反：这段文案要能服务别的学科、别的学生，
        # 而它一旦写死，改起来就得再翻一遍所有调用方。
        encouragements = {
            "on_track": "节奏跟得上，保持住就行。",
            "warning": f"落后 {gap} 周，但每天多花 30 分钟就能追上。",
            "critical": "落后得有点多了。现在开始不算晚 —— 先把最该补的几块挑出来，逐个击破。",
        }
        return encouragements.get(urgency, "从最小的一块开始。")

    # ═══════════════════════════════════════
    # 主动督促消息生成 (LLM)
    # ═══════════════════════════════════════

    async def generate_reminder(
        self,
        student_name: str,
        pace: PaceReport,
        today_reviews: list[dict],
        upcoming_deadline: Optional[str] = None,
    ) -> str:
        """
        生成个性化督促消息

        Args:
            student_name: 学生昵称
            pace: 节奏报告
            today_reviews: 今日待复习知识点
            upcoming_deadline: 即将截止的作业

        Returns:
            自然语言的督促消息
        """
        review_list = "\n".join(
            f"- {r['node_name']} ({r['urgency']}, 预估掌握度{r['current_mastery']:.0%})"
            for r in today_reviews[:5]
        ) if today_reviews else "- 暂无待复习"

        deadline_text = f"即将截止: {upcoming_deadline}" if upcoming_deadline else ""

        prompt = f"""你是一位关心学生的AI学习教练。请给{student_name}写一条简短、温暖、有行动力的学习提醒。

当前状态:
- 课程进度: 第{pace.course_week}周
- 你的进度: 第{pace.student_effective_week}周
- 状态: {pace.message}
{deadline_text}

今日待复习:
{review_list}

{pace.motivation}

要求:
- 100字以内
- 先肯定再建议
- 有具体行动项
- 语气温暖不pushy"""

        try:
            result = await llm_client.chat(
                messages=[{"role": "user", "content": prompt}],
                provider=ModelProvider.DEEPSEEK,
                max_tokens=200,
            )
            return result.get("content", "").strip()
        except Exception as e:
            return f"{student_name}，记得今天复习。{pace.message}"

    # ═══════════════════════════════════════
    # 综合仪表盘
    # ═══════════════════════════════════════

    def get_dashboard(
        self,
        student_name: str,
        course_week: int,
        mastery: dict[str, float],
        activity: StudentPace,
    ) -> dict:
        """生成学生学习仪表盘摘要"""
        pace = self.check_pace(course_week, mastery, activity)

        from src.personalization.memory_scheduler import ebbinghaus
        reviews = ebbinghaus.get_today_reviews()
        stats = ebbinghaus.get_stats()

        return {
            "student": student_name,
            "pace": {
                "course_week": pace.course_week,
                "student_week": pace.student_effective_week,
                "gap": pace.gap_weeks,
                "on_track": pace.is_on_track,
                "message": pace.message,
            },
            "memory": {
                "today_reviews": len(reviews),
                "at_risk": stats["at_risk"],
                "mastery_rate": stats["mastery_rate"],
            },
            "activity": {
                "completed": activity.completed_assignments,
                "total": activity.total_assignments,
                "avg_score": activity.avg_score,
                "days_since_active": activity.days_since_last_activity,
            },
            "catch_up_plan": pace.catch_up_plan,
        }


pace_tracker = PaceTracker()
