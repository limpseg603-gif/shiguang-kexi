"""学习路径生成 —— 把缺口知识点排成「今天学什么」的日计划。

## 一条不可违背的约束：拓扑序

历史缺陷（D1）：旧实现先取拓扑序，再按 ``(priority, difficulty)`` 重排整个
序列 —— 「先学简单的」听起来体贴，实际会把**前置知识点排到后继之后**。
学生照着学会卡住：讲二叉树遍历时还没学过二叉树。

正确做法是：拓扑序给**约束**，日计划只在「同一层的就绪节点」之间做分配。
本实现因此从不整体重排，只在每轮从「前置已满足」的节点里挑。

## 一条确定性约束（D5）

同一份输入必须产出同一份计划。所有集合都先转成有序列表再遍历，
排序键用 ``(章, 难度, id)`` —— 不依赖 Python 的哈希顺序。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

from loguru import logger

from src.config import settings
from src.knowledge_graph.builder import kg_builder
from src.knowledge_graph.query import kg_query

__all__ = ["LearningTask", "LearningPath", "LearningPathGenerator"]

#: 掌握度达标线（与 study_units / study_planner 同一口径）
MASTERY_THRESHOLD = 0.7


@dataclass
class LearningTask:
    """日计划里的一条任务。"""

    node_id: str
    node_name: str
    chapter: str = ""
    minutes: int = 30
    difficulty: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "chapter": self.chapter,
            "minutes": self.minutes,
            "difficulty": self.difficulty,
        }


@dataclass
class LearningPath:
    """一份学习路径。"""

    student_id: str = ""
    generated_for: str = ""
    daily_plan: list[list[LearningTask]] = field(default_factory=list)
    unscheduled: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "student_id": self.student_id,
            "generated_for": self.generated_for,
            "days": [
                {"day": index + 1, "tasks": [t.to_dict() for t in day]}
                for index, day in enumerate(self.daily_plan)
            ],
            "unscheduled": list(self.unscheduled),
        }


class LearningPathGenerator:
    """按拓扑约束把缺口排进若干天。"""

    def __init__(self, hours_per_day: Optional[float] = None) -> None:
        self._hours_per_day = float(
            hours_per_day if hours_per_day is not None else settings.default_hours_per_day
        )

    def generate(
        self,
        student_id: str = "",
        mastery: Optional[dict[str, float]] = None,
        course_week: int = 1,
        *,
        days: int = 7,
        target_node: Optional[str] = None,
    ) -> LearningPath:
        """生成学习路径。

        Args:
            student_id: 学生标识（仅用于回显，不影响算法）
            mastery: ``{node_id: 掌握度}``
            course_week: 当前教学周（用于标题，不影响排序）
            days: 生成多少天
            target_node: 指定目标时只排它的前置闭包；为空则排全部缺口
        """
        mastery = mastery or {}
        scope = self._scope(mastery, target_node)
        order = self._topo(scope)

        budget = max(15, int(round(self._hours_per_day * 60)))
        plan = LearningPath(
            student_id=student_id,
            generated_for=date.today().isoformat(),
        )

        remaining = list(order)
        day_index = 0
        while remaining and day_index < max(1, int(days)):
            today: list[LearningTask] = []
            used = 0
            # 每轮只从「前置已满足」的头部取，取完再刷新就绪集合
            progressed = True
            while remaining and used < budget and progressed:
                progressed = False
                done = set(mastery) | {t.node_id for d in plan.daily_plan for t in d} | {
                    t.node_id for t in today
                }
                for nid in list(remaining):
                    if not self._ready(nid, done):
                        continue
                    node = kg_builder.get_node(nid)
                    if node is None:
                        remaining.remove(nid)
                        continue
                    minutes = max(15, int(round(node.estimated_hours * 60)))
                    if used + minutes > budget and today:
                        continue
                    today.append(
                        LearningTask(
                            node_id=nid,
                            node_name=node.name,
                            chapter=node.chapter,
                            minutes=minutes,
                            difficulty=node.difficulty,
                        )
                    )
                    remaining.remove(nid)
                    used += minutes
                    progressed = True
                    if used >= budget:
                        break
            if not today:
                break
            plan.daily_plan.append(today)
            day_index += 1

        plan.unscheduled = list(remaining)
        if remaining:
            logger.info(
                f"学习路径：{len(remaining)} 个知识点未排入 {days} 天预算（"
                f"每日 {self._hours_per_day} 小时），已如实记在 unscheduled"
            )
        return plan

    # ── 内部 ──

    @staticmethod
    def _scope(mastery: dict[str, float], target_node: Optional[str]) -> list[str]:
        if target_node:
            path = kg_query.get_learning_path(set(mastery), target_node)
            return [n.id for n in path]
        gap = [
            node.id
            for node in kg_builder.get_all_nodes()
            if float(mastery.get(node.id, 0.0) or 0.0) < MASTERY_THRESHOLD
        ]
        return gap

    @staticmethod
    def _topo(node_ids: list[str]) -> list[str]:
        from src.knowledge_graph.sequencing import deterministic_topo_order

        # 排序后再传入，避免上游集合顺序影响拓扑排序的平局裁决
        return deterministic_topo_order(sorted(node_ids))

    @staticmethod
    def _ready(node_id: str, done: set[str]) -> bool:
        return all(prereq.id in done for prereq in kg_query.get_prerequisites(node_id))
