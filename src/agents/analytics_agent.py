"""
Analytics Agent — 偏科 / 节奏 / 干预 学情分析

核心设计：
- 数据经 Bus 向 PlatformAgent 拉取（get_assignment_stats / get_student_list）——
  体现 T4/D3 的跨 Agent 协商协作，而非直接持有连接器。
- 偏科统计为**确定性纯计算**（不依赖 LLM），保证 E2E 可测、可复现；
  结论文案用确定性模板生成（演示时可另接 LLM 润色，不影响数据正确性）。
- 输出结构化结果（topics/weak/strong/conclusion），供 PlatformAgent 发讨论区、
  学生 Agent 与前端直接消费。
"""

from __future__ import annotations
from typing import Any, Optional

from loguru import logger

from src.agents.base import BaseAgent
from src.llm.schemas import ModelProvider

ANALYTICS_SYSTEM_PROMPT = """你是教学系统的学情分析 Agent，负责：
1. **偏科分析**：识别班级整体的知识薄弱点与优势点
2. **节奏分析**：评估学生学习进度是否掉队
3. **干预建议**：基于分析结果给出可执行的教学干预方案

你不直接访问平台，数据统一经 Bus 向 PlatformAgent 请求。
分析结论要具体、可执行，避免空泛。"""


class AnalyticsAgent(BaseAgent):
    """学情分析 Agent（偏科/节奏/干预）"""

    def __init__(self, bus: Optional["object"] = None):
        super().__init__(
            name="analytics_agent",
            system_prompt=ANALYTICS_SYSTEM_PROMPT,
            default_model=ModelProvider.DEEPSEEK,
            bus=bus,
        )
        self.register_capability("analyze_subject_bias", self._cap_analyze_subject_bias)
        self.register_capability("analyze_pace", self._cap_analyze_pace)
        self.register_capability("generate_intervention", self._cap_generate_intervention)
        self.register_capability("analyze_my_progress", self._cap_analyze_my_progress)

    async def _cap_analyze_my_progress(self, payload: dict[str, Any]) -> Any:
        payload = payload or {}
        return await self.analyze_my_progress(
            topic=payload.get("topic", ""),
            my_data=payload.get("my_data"),
            chapter_progress=payload.get("chapter_progress"),
        )

    # ═══════════════════════════════════════
    # 偏科分析（核心）
    # ═══════════════════════════════════════

    async def analyze_subject_bias(
        self,
        course_id: str,
        weak_threshold: float = 60.0,
        strong_threshold: float = 85.0,
    ) -> dict[str, Any]:
        """
        分析我自己各知识点的得分强弱：经 Bus 拉取我的作业数据 → 划分强弱。

        2026-09-14：语义由「班级偏科」改为「我的得分强弱」，数据源改为
        学生自己的作业统计（原班级统计需教师身份，已删除）。

        Returns:
            {course_id, topics, weak, strong, conclusion}
        """
        # ── D3 协同：经 Bus 向 PlatformAgent 请求数据 ──
        # 2026-09-14：原实现还要经 Bus 拉 get_student_list（全班名单），
        # 属教师视角能力已删除。学生端只需自己的作业统计。
        stats = await self.request_capability(
            "get_assignment_stats", {"course_id": course_id}
        )

        topics = self._extract_topic_scores(stats, None)
        weak = {t: s for t, s in topics.items() if s < weak_threshold}
        strong = {t: s for t, s in topics.items() if s >= strong_threshold}
        conclusion = self._render_bias_conclusion(course_id, topics, weak, strong)

        logger.info(
            f"📊 [AnalyticsAgent] 偏科分析 课程{course_id}: "
            f"{len(topics)} 知识点，薄弱 {len(weak)}，优势 {len(strong)}"
        )
        return {
            "course_id": course_id,
            "topics": topics,
            "weak": weak,
            "strong": strong,
            "weak_threshold": weak_threshold,
            "strong_threshold": strong_threshold,
            "conclusion": conclusion,
        }

    # ═══════════════════════════════════════
    # 节奏分析
    # ═══════════════════════════════════════

    async def analyze_pace(self, course_id: str, lag_threshold: float = 0.5) -> dict[str, Any]:
        """评估学生进度是否掉队：平均进度 + 落后人数。"""
        students = await self.request_capability(
            "get_student_list", {"course_id": course_id}
        )
        progresses = [
            float(s.get("progress", 0.0))
            for s in students
            if isinstance(s, dict) and s.get("progress") is not None
        ] if isinstance(students, list) else []

        if not progresses:
            return {
                "course_id": course_id,
                "avg_progress": None,
                "conclusion": f"课程 {course_id} 暂无学生进度数据。",
            }

        avg = sum(progresses) / len(progresses)
        lagging = [p for p in progresses if p < lag_threshold]
        conclusion = (
            f"课程 {course_id} 平均进度 {avg*100:.1f}%，"
            f"{len(lagging)}/{len(progresses)} 名学生进度低于 {lag_threshold*100:.0f}%。"
            + ("建议对落后学生进行重点督促。" if lagging else "整体进度良好。")
        )
        logger.info(f"⏱️ [AnalyticsAgent] 节奏分析 课程{course_id}: 平均进度 {avg:.2f}")
        return {
            "course_id": course_id,
            "avg_progress": round(avg, 3),
            "lagging_count": len(lagging),
            "total": len(progresses),
            "conclusion": conclusion,
        }

    # ═══════════════════════════════════════
    # 我的学情（学生自评）
    # ═══════════════════════════════════════
    #
    # 从原 TeacherAgent.analyze_learning 迁移而来（2026-09-14 学生端收口）。
    # 判定依据仍是「谁使用」：同一套掌握度数据，教师看它是「学情分析」，
    # 学生看它是「我的学情」。归属改到学生侧，措辞改为第一人称自评，
    # 输出建议是给自己下一步怎么做，而不是给教师的教学建议。

    ANALYSIS_SCHEMA = {
        "type": "object",
        "properties": {
            "overall_assessment": {"type": "string"},
            "strong_points": {"type": "array", "items": {"type": "string"}},
            "weak_points": {"type": "array", "items": {"type": "string"}},
            "recommendations": {"type": "array", "items": {"type": "string"}},
            "difficulty_adjustment": {"type": "string"},
            "focus_topics": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["overall_assessment", "weak_points", "recommendations"],
        "additionalProperties": False,
    }

    async def analyze_my_progress(
        self,
        topic: str,
        my_data: Optional[dict] = None,
        chapter_progress: Optional[dict] = None,
    ) -> dict[str, Any]:
        """就某个知识点给自己出一份掌握情况自评与下一步建议。"""
        from src.llm.client import llm_client
        from src.llm.schemas import ModelProvider

        context_parts = [f"自评目标知识点: 「{topic}」"]
        if chapter_progress:
            context_parts.append(f"我的章节进度: {chapter_progress}")
        if my_data:
            context_parts.append(f"我的学习数据: {my_data}")

        prompt = (
            "\n".join(context_parts)
            + "\n\n请以「我自己」的视角评估掌握情况（不要说『该学生』），"
              "指出我的薄弱点，并给出我下一步可以立刻执行的具体动作。"
        )

        result = await llm_client.chat_json(
            messages=[
                {"role": "system", "content": "你是学习分析师，用第一人称帮学生看清自己的掌握情况。"},
                {"role": "user", "content": prompt},
            ],
            json_schema=self.ANALYSIS_SCHEMA,
            provider=ModelProvider.DEEPSEEK,
            temperature=0.3,
        )

        logger.info(f"📊 我的学情分析完成: 「{topic}」")
        return result

    # ═══════════════════════════════════════
    # 干预建议
    # ═══════════════════════════════════════

    async def generate_intervention(
        self,
        course_id: str,
        weak_topics: Optional[list[str]] = None,
        lagging_count: int = 0,
    ) -> dict[str, Any]:
        """基于薄弱点与掉队情况生成可执行干预建议（确定性模板）。"""
        weak_topics = weak_topics or []
        interventions: list[dict[str, str]] = []
        for t in weak_topics:
            interventions.append({
                "target": t,
                "type": "补充讲解 + 针对性练习",
                "action": f"针对「{t}」安排一次专题复习课，并发布 3-5 道递进练习题。",
            })
        if lagging_count > 0:
            interventions.append({
                "target": "进度落后学生",
                "type": "督促 + 个别辅导",
                "action": f"对 {lagging_count} 名进度落后学生推送提醒，安排答疑时间。",
            })
        if not interventions:
            interventions.append({
                "target": "全班",
                "type": "保持节奏",
                "action": "当前学情良好，按原计划推进，可适当增加拔高内容。",
            })

        logger.info(f"🛠️ [AnalyticsAgent] 干预建议 课程{course_id}: {len(interventions)} 条")
        return {
            "course_id": course_id,
            "weak_topics": weak_topics,
            "lagging_count": lagging_count,
            "interventions": interventions,
        }

    # ═══════════════════════════════════════
    # 数据抽取与结论渲染（确定性，供测试断言）
    # ═══════════════════════════════════════

    def _extract_topic_scores(self, stats: Any, students: Any) -> dict[str, float]:
        """从作业统计/学生数据中提炼 {知识点: 平均分}，多来源容错。"""
        topics: dict[str, float] = {}
        if isinstance(stats, dict):
            for d in stats.get("details") or []:
                if isinstance(d, dict) and "topic" in d:
                    topics[str(d["topic"])] = float(d.get("avg_score", 0.0))
            ts = stats.get("topic_scores")
            if isinstance(ts, dict):
                for t, s in ts.items():
                    topics[str(t)] = float(s)

        if not topics and isinstance(students, list):
            agg: dict[str, list[float]] = {}
            for stu in students:
                st = stu.get("topics") if isinstance(stu, dict) else None
                if isinstance(st, dict):
                    for t, s in st.items():
                        agg.setdefault(str(t), []).append(float(s))
            for t, scores in agg.items():
                topics[t] = round(sum(scores) / len(scores), 1)
        return topics

    def _render_bias_conclusion(
        self,
        course_id: str,
        topics: dict[str, float],
        weak: dict[str, float],
        strong: dict[str, float],
    ) -> str:
        if not topics:
            return f"课程 {course_id} 暂无可分析的按知识点成绩数据。"
        # 2026-09-14：措辞由「班级偏科 / 教学建议」改为「我的得分分析 / 自我改进建议」。
        # 同时去掉 emoji —— 与前端「界面零 emoji」的设计合约保持一致。
        lines = [f"## 我的得分分析（课程 {course_id}）", ""]
        if weak:
            lines.append(f"**得分偏低的知识点（{len(weak)} 项）：**")
            for t, s in sorted(weak.items(), key=lambda x: x[1]):
                lines.append(f"- {t}：平均 {s:.1f} 分")
        else:
            lines.append("**未发现明显偏低的得分点。**")
        lines.append("")
        if strong:
            lines.append(f"**得分较好的知识点（{len(strong)} 项）：**")
            for t, s in sorted(strong.items(), key=lambda x: -x[1]):
                lines.append(f"- {t}：平均 {s:.1f} 分")
            lines.append("")
        lines.append(
            "建议：先把得分偏低的这几项各做一轮针对性练习，再进入下一章。"
            if weak else "建议：保持当前节奏，可以开始尝试更高难度的题。"
        )
        return "\n".join(lines)

    # ═══════════════════════════════════════
    # Bus 能力适配（async (payload) -> Any）
    # ═══════════════════════════════════════

    async def _cap_analyze_subject_bias(self, payload: dict[str, Any]) -> Any:
        payload = payload or {}
        return await self.analyze_subject_bias(
            course_id=payload["course_id"],
            weak_threshold=payload.get("weak_threshold", 60.0),
            strong_threshold=payload.get("strong_threshold", 85.0),
        )

    async def _cap_analyze_pace(self, payload: dict[str, Any]) -> Any:
        payload = payload or {}
        return await self.analyze_pace(
            course_id=payload["course_id"],
            lag_threshold=payload.get("lag_threshold", 0.5),
        )

    async def _cap_generate_intervention(self, payload: dict[str, Any]) -> Any:
        payload = payload or {}
        return await self.generate_intervention(
            course_id=payload["course_id"],
            weak_topics=payload.get("weak_topics"),
            lagging_count=payload.get("lagging_count", 0),
        )

    async def handle(self, action: str, **kwargs) -> dict[str, Any]:
        if action in self._capabilities:
            return await self._capabilities[action]["handler"](kwargs)
        return {"error": f"未知动作: {action}"}
