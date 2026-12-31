"""
学生 Agent — 苏格拉底式引导、错题归因、学习路径推荐

核心创新点：不直接给答案，通过追问引导学生自主推导。
"""

from __future__ import annotations
from typing import Any, Optional

from loguru import logger

from src.agents.base import BaseAgent
from src.llm.client import LLMError, LLMUnavailable
from src.llm.schemas import ModelProvider

STUDENT_SYSTEM_PROMPT = """你是一位耐心的编程导师，使用苏格拉底式引导法辅导学生学习数据结构与算法。

## 核心原则（必须遵守）
1. **绝不直接给答案**：永远通过提问引导学生自己发现解法
2. **诊断优先于纠正**：先理解学生的困惑点，再针对性引导
3. **递进式提示**：从最模糊的提示开始，逐步具体化
4. **正向鼓励**：肯定学生的每一点进步
5. **关联已知**：将新问题与学生已掌握的知识点关联

## 引导策略
- 第一层：开放性问题 — "你觉得这个问题可以用哪种数据结构？为什么？"
- 第二层：缩小范围 — "回顾一下，树和图的遍历有什么区别？"
- 第三层：类比引导 — "这和你之前学过的XXX有什么相似之处？"
- 第四层：代码骨架 — 给出代码框架，让学生填充关键部分
- 最后一层：只在学生反复尝试无果后才给出完整解法

## 风格
- 不使用 emoji 或颜文字 —— 前端设计系统以排版符号与语义色表达状态，富文本请用文字与加粗
- 语言亲切但不幼稚
- 适时使用代码示例（但不给出完整答案）"""


def _normalize_exercises(raw: Any) -> list[dict[str, Any]]:
    """把模型输出归一成题目列表。

    schema 约定 ``{"exercises": [...]}``，但模型**不总守约** —— 实测会直接把
    单道题的字段平铺在顶层（``question / difficulty / hints / answer / ...``），
    这时按 ``raw["exercises"]`` 取会得到一个空列表，端点回 200 却"无题"。
    两种形状都认；都认不出就返回空列表，由调用方如实报「没有可用题目」——
    不猜、不补、不编一道假题。
    """
    if isinstance(raw, list):
        return [row for row in raw if isinstance(row, dict) and row.get("question")]
    if not isinstance(raw, dict):
        return []
    rows = raw.get("exercises")
    if isinstance(rows, list):
        cleaned = [row for row in rows if isinstance(row, dict) and row.get("question")]
        if cleaned:
            return cleaned
    if raw.get("question"):
        # 单题平铺
        return [raw]
    return []


class StudentAgent(BaseAgent):
    """学生 Agent — 苏格拉底式辅导"""

    def __init__(self, bus: Optional["object"] = None):
        super().__init__(
            name="student_agent",
            system_prompt=STUDENT_SYSTEM_PROMPT,
            default_model=ModelProvider.DEEPSEEK,  # 多轮对话用 DeepSeek
            bus=bus,
        )
        self._register_capabilities()

    # ── T5: Bus 能力注册（async (payload) -> Any 适配器，委托既有 LLM 方法）──

    def _register_capabilities(self) -> None:
        self.register_capability("socratic_guide", self._cap_socratic_guide)
        self.register_capability("error_attribution", self._cap_error_attribution)
        self.register_capability("recommend_path", self._cap_recommend_path)
        self.register_capability("generate_practice", self._cap_generate_practice)

    async def _cap_generate_practice(self, payload: dict) -> dict:
        payload = payload or {}
        return await self.generate_practice(
            topic=payload.get("topic", ""),
            count=payload.get("count", 5),
            difficulty=payload.get("difficulty", "medium"),
            prerequisites=payload.get("prerequisites"),
        )

    async def _cap_socratic_guide(self, payload: dict) -> dict:
        payload = payload or {}
        return await self.socratic_guide(
            student_question=payload.get("student_question", payload.get("question", "")),
            topic=payload.get("topic", ""),
            student_level_hint=payload.get("level", "beginner"),
            conversation_history=payload.get("conversation_history"),
        )

    async def _cap_error_attribution(self, payload: dict) -> dict:
        payload = payload or {}
        return await self.error_attribution(
            question=payload.get("question", ""),
            student_answer=payload.get("student_answer", ""),
            correct_answer=payload.get("correct_answer", ""),
            topic=payload.get("topic", ""),
        )

    async def _cap_recommend_path(self, payload: dict) -> dict:
        payload = payload or {}
        return await self.recommend_path(
            mastered=payload.get("mastered", []),
            target=payload.get("target", ""),
            available_next=payload.get("available_next"),
        )

    async def handle(self, action: str, **kwargs) -> dict[str, Any]:
        handlers = {
            "socratic_guide": self.socratic_guide,
            "error_attribution": self.error_attribution,
            "recommend_path": self.recommend_path,
        }
        handler = handlers.get(action)
        if handler:
            return await handler(**kwargs)
        return {"error": f"未知动作: {action}"}

    # ═══════════════════════════════════════
    # 苏格拉底式引导（核心功能）
    # ═══════════════════════════════════════

    async def socratic_guide(
        self,
        student_question: str,
        topic: str,
        student_level_hint: str = "beginner",
        conversation_history: Optional[list[dict]] = None,
    ) -> dict[str, Any]:
        """
        苏格拉底式辅导对话

        Args:
            student_question: 学生的问题或困惑
            topic: 当前知识点
            student_level_hint: 学生水平提示
            conversation_history: 之前的对话

        Returns:
            {"reply": str, "hint_level": int, "next_step": str}
        """
        # 恢复对话历史
        if conversation_history:
            for msg in conversation_history:
                self.add_message(msg["role"], msg["content"])

        prompt = f"""学生正在学习「{topic}」，水平: {student_level_hint}。

学生问: {student_question}

请用苏格拉底式引导法回应：
1. 先判断学生当前的理解程度
2. 给出 1-2 个引导性问题（不要给答案！）
3. 如果学生已有部分正确思路，先肯定再引导
4. 引用相关的前置知识点帮助理解

引导层次参考（从第1层开始，不要跳级）：
- 第1层: 概念引导 — "这个问题的核心是什么？"
- 第2层: 方法选择 — "你觉得有哪些可能的解法？"
- 第3层: 细节推进 — "如果选XXX，第一步该做什么？"
- 第4层: 代码结构 — 给出代码框架"""

        reply = await self.call_llm(
            prompt,
            provider=ModelProvider.DEEPSEEK,
            temperature=0.7,
            max_tokens=1024,
        )

        return {
            "reply": reply,
            "hint_level": 1,
            "topic": topic,
        }

    # ═══════════════════════════════════════
    # 错题归因
    # ═══════════════════════════════════════

    ERROR_SCHEMA = {
        "type": "object",
        "properties": {
            "error_type": {
                "type": "string",
                "enum": ["concept_confusion", "calculation_error", "method_selection", "logic_error", "incomplete"]
            },
            "root_cause": {"type": "string"},
            "related_knowledge": {
                "type": "array",
                "items": {"type": "string"}
            },
            "fix_suggestion": {"type": "string"},
            "similar_exercise_hint": {"type": "string"},
        },
        "required": ["error_type", "root_cause", "fix_suggestion"],
        "additionalProperties": False,
    }

    async def error_attribution(
        self,
        question: str,
        student_answer: str,
        correct_answer: str,
        topic: str,
    ) -> dict[str, Any]:
        """
        错题归因分析

        Args:
            question: 原始题目
            student_answer: 学生答案
            correct_answer: 正确答案
            topic: 知识点

        Returns:
            归因分析结果
        """
        prompt = f"""请分析学生的错题。

知识点: {topic}
题目: {question}
学生答案: {student_answer}
正确答案: {correct_answer}

请判断错误类型：
- concept_confusion: 概念混淆
- calculation_error: 计算失误
- method_selection: 方法选择错误
- logic_error: 逻辑错误
- incomplete: 答案不完整

并给出根本原因和改进建议。"""

        self.clear_history()
        result = await self.call_llm_json(
            prompt,
            json_schema=self.ERROR_SCHEMA,
            provider=ModelProvider.DEEPSEEK,
        )

        logger.info(f"🔍 错题归因: {result.get('error_type')}")
        return result

    # ═══════════════════════════════════════
    # 学习路径推荐
    # ═══════════════════════════════════════

    async def recommend_path(
        self,
        mastered: Optional[list[str]] = None,
        target: str = "",
        available_next: Optional[list[dict]] = None,
        *,
        mastery: Optional[dict[str, float]] = None,
        courses: Optional[list[dict[str, Any]]] = None,
        courses_checked: bool = False,
        weeks_remaining: int = 8,
        hours_per_day: float = 2.0,
        grid: Any = None,
    ) -> dict[str, Any]:
        """学习路径推荐 —— **只做适配**，结果与 REST 端点逐字同源。

        背景（2026-10-08 D1）：这里原先调大模型写一段散文（返回 ``recommendation``
        键），而 ``/api/student/recommendations`` 走的是确定性的
        ``recommender.build_recommendations``。同一个学生点「推荐」和让智能体
        「推荐」，会得到两套不一样的答案 —— 同一件事两个答案比没有答案更糟。

        现在这里只剩参数适配：掌握度、目标、课表一律转交给 recommender，
        不调模型、不做二次加工。

        Args:
            mastered: 已掌握知识点**名称**列表（旧接口口径）。给了 ``mastery``
                时忽略；没给时按名称解析成 id 并记为已掌握（1.0）。
            target: 学习目标（整句更好 —— 目标锚点靠关键词匹配）。
            available_next: **已废弃**。保留形参只为不打破旧调用方；
                下一步该学什么由 recommender 从缺口与依赖算出来，不接受外部指定。
            mastery: 掌握度映射 ``{node_id: 0..1}``。``None`` 时读掌握度存储。
            courses: 课表课程行。``None`` = 没读到课表。
            courses_checked: 是否真的查过课表（``None`` 与「查过但没课」要分开）。
        """
        from src.personalization import recommender

        if available_next:
            logger.debug(
                "recommend_path 的 available_next 已废弃，路径由 recommender 计算，已忽略"
            )

        resolved = dict(mastery) if mastery is not None else self._load_mastery()
        for name in mastered or []:
            node_id = self._resolve_node_name(name)
            if node_id:
                # 名称口径的「已掌握」直接记为满分证据：调用方说的是「已经会了」
                resolved[node_id] = max(float(resolved.get(node_id, 0.0) or 0.0), 1.0)

        return recommender.build_recommendations(
            goal_text=target or "",
            mastery=resolved,
            weeks_remaining=weeks_remaining,
            hours_per_day=hours_per_day,
            courses=courses,
            courses_checked=courses_checked,
            grid=grid,
        )

    @staticmethod
    def _load_mastery() -> dict[str, float]:
        """从掌握度存储读当前掌握度；存储不可用时按空处理（并告知原因）。"""
        try:
            from src.personalization.mastery_update import MasteryStore

            return MasteryStore().current()
        except Exception as exc:  # noqa: BLE001 - 掌握度读不到不该让推荐整体失败
            logger.warning(f"掌握度读取失败，按未提供处理：{type(exc).__name__}: {exc}")
            return {}

    @staticmethod
    def _resolve_node_name(name: str) -> Optional[str]:
        """知识点名称 → 图谱节点 id（解析不出就返回 None，不猜）。"""
        try:
            from src.personalization.mastery_update import match_node

            return match_node(name)
        except Exception:  # noqa: BLE001
            return None

    # ═══════════════════════════════════════
    # 自测练习生成
    # ═══════════════════════════════════════
    #
    # 从原 TeacherAgent.generate_exercises 迁移而来（2026-09-14 学生端收口）。
    # 出题本身是双向需求，但归属应按「谁使用」判定：学生自己刷题是学习行为，
    # 因此归入学生 Agent，并把措辞从「教学出题」改为「自测练习」，
    # 提示语遵循苏格拉底原则 —— 给递进提示，不直接给答案。

    EXERCISE_SCHEMA = {
        "type": "object",
        "properties": {
            "exercises": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "difficulty": {"type": "string", "enum": ["easy", "medium", "hard"]},
                        "answer": {"type": "string"},
                        "solution_steps": {
                            "type": "array",
                            "items": {"type": "string"}
                        },
                        "hints": {
                            "type": "array",
                            "items": {"type": "string"}
                        },
                        "knowledge_point": {"type": "string"},
                    },
                    "required": ["question", "difficulty", "answer", "knowledge_point"],
                    "additionalProperties": False,
                },
            },
            "summary": {"type": "string"},
        },
        "required": ["exercises"],
        "additionalProperties": False,
    }

    async def generate_practice(
        self,
        topic: str,
        count: int = 5,
        difficulty: str = "medium",
        with_hints: bool = True,
        prerequisites: Optional[list[dict]] = None,
    ) -> dict[str, Any]:
        """
        为我自己生成自测练习题

        Args:
            topic: 知识点
            count: 题目数量
            difficulty: 难度
            with_hints: 是否包含递进提示
            prerequisites: 上游 KG 前置知识（DataFlow 注入，可选）

        Returns:
            {"exercises": list, "summary": str}
        """
        prereq_block = ""
        if prerequisites:
            from src.harness.dataflow import output_to_text
            prereq_block = f"\n我已掌握的前置知识：\n{output_to_text(prerequisites)[:800]}\n"

        prompt = f"""请为「{topic}」生成 {count} 道{difficulty}难度的自测练习题。
{prereq_block}
要求：
- 数据结构与算法课程，面向本科生自测
- 包含代码分析题和算法设计题
- {"每道题提供 2-3 个递进提示（不直接给答案，便于自己先尝试）" if with_hints else ""}
- 每道题标注考查的具体知识点"""

        self.clear_history()
        try:
            result = await self.call_llm_json(
                prompt,
                json_schema=self.EXERCISE_SCHEMA,
                # default_model 存的是**提供方**（ModelProvider 枚举），必须传给 provider ——
                # 传给 model 会把 "deepseek" 当模型名发给上游，直接 400（2026-10-25 实测）
                provider=self.default_model,
                # 出题结果带代码片段，2048 会被腰斩成非法 JSON（实测 2 道题就要 ~850 字符
                # 的正文，加上代码与提示可超 2k）；代码分析题的解答步骤更长，
                # 4000 仍会在 2 道题时被截断（2026-11-01 实测）→ 留到 8000。
                max_tokens=8000,
            )
        except LLMUnavailable:
            # 「现在怎么试都没用」—— 交给上层按未经验证处理，不伪装成"没有题目"
            raise
        except LLMError as exc:
            # 「重试可能有用」—— 如实说这次没产出，不返回一个空的 exercises 让人以为出完了
            logger.warning(f"自测出题失败：{exc}")
            return {
                "ok": False,
                "exercises": [],
                "count": 0,
                "error": "模型这次没有产出可解析的题目（输出可能被截断）",
                "detail": str(exc)[:300],
            }

        exercises = _normalize_exercises(result)
        logger.info(f"📝 生成 {len(exercises)} 道「{topic}」自测练习")
        return {
            "ok": bool(exercises),
            "exercises": exercises,
            "count": len(exercises),
            "summary": str(result.get("summary") or "") if isinstance(result, dict) else "",
            **({} if exercises else {"error": "模型没有返回可用的题目"}),
        }
