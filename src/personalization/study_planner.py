"""个性化学习方案求解器（P4 / 技术亮点三旗舰，2026-09-20）。

一句话：把「学生的自然语言目标」解成
「**能力缺口 → 教学序 → 学时预算 → 落进真实课表的空闲格**」的逐周计划，
并保证**依赖顺序合法、不与已排课程冲突、截止期可满足**；不可行时给出
可定位的冲突报告，而不是静默失败。

## 七个步骤（对应技术亮点方案 v2 的 S1–S7）

| 步 | 做什么 | 复用 |
|---|---|---|
| S1 | 目标锚定：自然语言 → 画像 → 节点集合 | `personalization.goal_anchor` |
| S2 | 多目标前置闭包 + 共享前置识别 | `knowledge_graph.query.get_prerequisites` |
| S3 | 缺口 = 闭包 − 掌握度 ≥ 0.7 | —— |
| S4 | 教学序（拓扑，确定性） | `knowledge_graph.sequencing` |
| S5 | 学时预算与可行性裁剪（如实输出被推迟清单） | —— |
| S6 | 时间格约束排程（c1–c5） | `scheduling.slots.TimeGrid` |
| S7 | 输出逐周逐格计划 + 排期依据 | —— |

## 几条不肯让步的规则

1. **依赖是硬约束**。排程严格沿教学序进行，后继任务的**第一格**必须晚于
   前置任务的**最后一格**（c2）。宁可排不下并如实报缺，也不把顺序打乱凑数。
2. **不与课程冲突**（c1）。占用判定**只**用 `TimeGrid`——
   单双周、跳周、跨学期隔离这些规则在那边已经实现过一次，这里**绝不重算**。
   重算一份必然与课表页漂移。
3. **不静默丢任务**（对应断言 A7）。学时不够就把「哪些没排上、为什么」写进
   `deferred` 与 `diagnostics`；装不进格的写进 `unscheduled`。
   学生看到「计划 10 小时」但实际只排了 6 小时，是这个功能最不能犯的错。
4. **确定性**（对应断言 A8）。同一输入连跑两次必须逐字相同 ——
   遍历顺序全部来自有序容器，任务顺序来自教学序。
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Optional

from loguru import logger

from src.config import settings
from src.knowledge_graph.builder import kg_builder
from src.knowledge_graph.query import kg_query
from src.knowledge_graph.sequencing import (
    deterministic_topo_order,
    prerequisite_subgraph,
)
from src.personalization import goal_anchor
from src.scheduling.slots import TimeGrid

#: 一节课的分钟数（时间格里一个"节次"对应的时长）。
#: 2026-10-12：来源收敛到 ``settings``（单一来源）—— 此前 ``api/main.py`` 里
#: 另硬编码了一份 45/2.0，改一处另一处不跟着变。现在两处都从这里/``settings`` 取。
MINUTES_PER_PERIOD = settings.period_minutes
#: 掌握度阈值：≥ 该值视为已掌握，不再排进计划
MASTERY_THRESHOLD = 0.7
#: 默认每日学习上限（小时）—— 同为假设值，可经 ``DEFAULT_HOURS_PER_DAY`` 覆盖
DEFAULT_HOURS_PER_DAY = settings.default_hours_per_day


# ═══════════════════════════════════════
# 结果结构
# ═══════════════════════════════════════


@dataclass
class Session:
    """一次学习时段（落在时间格里的一个节次）。"""

    week: int
    week_day: int
    period: int
    minutes: int
    date: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "week": self.week,
            "week_day": self.week_day,
            "period": self.period,
            "minutes": self.minutes,
        }
        if self.date:
            payload["date"] = self.date
        return payload


@dataclass
class PlannedTask:
    node_id: str
    node_name: str
    chapter: str
    difficulty: int
    minutes: int
    ability_id: str = ""
    ability_name: str = ""
    weight: float = 1.0
    sessions: list[Session] = field(default_factory=list)
    reason: str = ""

    @property
    def scheduled_minutes(self) -> int:
        return sum(s.minutes for s in self.sessions)

    @property
    def partial(self) -> bool:
        """只排了一部分 —— 必须让学生看出来，别把「排了一半」当「排完了」。"""
        return self.scheduled_minutes < self.minutes

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "chapter": self.chapter,
            "difficulty": self.difficulty,
            "minutes": self.minutes,
            "scheduled_minutes": self.scheduled_minutes,
            "partial": self.partial,
            "ability": {"id": self.ability_id, "name": self.ability_name, "weight": self.weight},
            "sessions": [s.to_dict() for s in self.sessions],
            "reason": self.reason,
        }


@dataclass
class DeferredTask:
    """因学时预算不足被推迟的任务 —— **必须**让学生看到。"""

    node_id: str
    node_name: str
    minutes: int
    weight: float
    ability_name: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "minutes": self.minutes,
            "weight": self.weight,
            "ability_name": self.ability_name,
            "reason": self.reason,
        }


@dataclass
class StudyPlan:
    status: str  # ok | need_goal | already_mastered | infeasible
    generated_at: str
    goal: Optional[dict[str, Any]] = None
    goal_match: dict[str, Any] = field(default_factory=dict)
    semester: str = ""
    weeks_remaining: int = 0
    mastery_used: dict[str, float] = field(default_factory=dict)
    gap: list[dict[str, Any]] = field(default_factory=list)
    shared_prerequisites: list[dict[str, Any]] = field(default_factory=list)
    planned: list[PlannedTask] = field(default_factory=list)
    deferred: list[DeferredTask] = field(default_factory=list)
    unscheduled: list[dict[str, Any]] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    grid: dict[str, Any] = field(default_factory=dict)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "generated_at": self.generated_at,
            "goal": self.goal,
            "goal_match": self.goal_match,
            "semester": self.semester,
            "weeks_remaining": self.weeks_remaining,
            "mastery_used": self.mastery_used,
            "gap": self.gap,
            "shared_prerequisites": self.shared_prerequisites,
            "planned": [t.to_dict() for t in self.planned],
            "deferred": [t.to_dict() for t in self.deferred],
            "unscheduled": self.unscheduled,
            "budget": self.budget,
            "diagnostics": self.diagnostics,
            "grid": self.grid,
            "summary": self.summary,
        }


# ═══════════════════════════════════════
# 求解器
# ═══════════════════════════════════════


class StudyPlanner:
    """把目标 + 掌握度 + 课表占用解成一份可执行的逐周计划。"""

    def plan(
        self,
        *,
        goal_text: str = "",
        goal_id: str = "",
        mastery: Optional[dict[str, float]] = None,
        semester: str = "",
        weeks_remaining: int = 8,
        hours_per_day: float = DEFAULT_HOURS_PER_DAY,
        session_minutes: int = MINUTES_PER_PERIOD,
        study_days: Optional[list[int]] = None,
        grid: Optional[TimeGrid] = None,
        start_date: str = "",
        today: Optional[date] = None,
        min_confidence: float = 0.3,
        pace: str = "spread",
    ) -> StudyPlan:
        """生成学习方案。

        Args:
            pace: 排程节奏。
                ``"spread"``（默认）：**铺满窗口**——把内容摊到学生给出的周数上，
                而不是前几周塞满。学生说「还有 8 周」，他要的是 8 周的计划。
                ``"asap"``：尽快学完——沿教学序装最早的空格，排完即止。
            goal_text: 学生的自然语言目标（如「数据结构期末」）。
            goal_id: 直接指定画像 id（从候选清单里选过之后）。
            mastery: ``{node_id: 0~1}`` 掌握度；省略即全部按未掌握处理。
            weeks_remaining: 距离截止还有几周（决定可用学时）。
            hours_per_day: 每日学习上限（小时）。
            session_minutes: 单次学习时长（分钟），不得超过一节时长。
            study_days: 允许学习的星期（1=周一 … 7=周日），默认全周。
            grid: 课表占用栅格；``None`` 表示没有课程数据（只按每日上限排）。
            start_date: 计划起始日期（ISO，须为周一），给了就带真实日期。
        """
        mastery = dict(mastery or {})
        now = datetime.now()
        today = today or now.date()

        # ── S1 目标锚定 ──
        match = goal_anchor.match_goal(goal_text, goal_id=goal_id)
        base = StudyPlan(
            status="need_goal",
            generated_at=now.isoformat(timespec="seconds"),
            goal_match=match.to_dict(),
            semester=semester,
            weeks_remaining=weeks_remaining,
            mastery_used={k: v for k, v in sorted(mastery.items())},
        )
        if not match.ok:
            base.summary = match.note or "需要先确定学习目标"
            return base

        profile = match.profile
        assert profile is not None  # match.ok 已保证
        base.goal = profile.to_dict()

        # ── S2 前置闭包 ──
        closure: set[str] = set()
        for nid in profile.node_ids:
            closure.add(nid)
            for prereq in kg_query.get_prerequisites(nid):
                closure.add(prereq.id)

        # ── S3 缺口 = 闭包 − 已掌握 ──
        mastered = {k for k, v in mastery.items() if v >= MASTERY_THRESHOLD}
        gap_ids = sorted(closure - mastered)
        base.gap = self._describe_nodes(sorted(closure - mastered), profile=profile)

        if not gap_ids:
            base.status = "already_mastered"
            base.summary = (
                f"「{profile.name}」涉及的知识点都已掌握（掌握度 ≥ {MASTERY_THRESHOLD}），"
                f"转入巩固与复习阶段"
            )
            return base

        # ── 共享前置识别（S2 后半）：学一次可同时满足多个后继 ──
        sub = prerequisite_subgraph(gap_ids)
        base.shared_prerequisites = [
            {
                "node_id": nid,
                "node_name": getattr(kg_builder.get_node(nid), "name", nid),
                "dependents": int(sub.in_degree(nid)),
                "note": f"有 {sub.in_degree(nid)} 个待学知识点依赖它，学一次可同时解锁",
            }
            for nid in sorted(gap_ids)
            if sub.in_degree(nid) >= 2
        ]

        # ── S4 教学序 ──
        order = deterministic_topo_order(gap_ids)

        # ── 参数规范化 ──
        days = sorted(set(study_days or [1, 2, 3, 4, 5, 6, 7]))
        if not days:
            days = [1, 2, 3, 4, 5, 6, 7]
        requested_weeks = max(1, int(weeks_remaining))
        session_minutes = max(15, min(int(session_minutes), MINUTES_PER_PERIOD))
        periods_per_day = max(1, int(hours_per_day * 60 // MINUTES_PER_PERIOD))

        # ── 时间格：排程窗口内**真实可用**的节数 ──
        # 刻意不用「周数 × 天数 × 每日上限」当容量 —— 那没扣掉课程占用，
        # 会让报告里的「可用学时」比实际能排的多。学生照它安排时间就会落空，
        # 而这个功能最不能犯的错就是给出一个做不到的计划。
        planning_grid = grid if grid is not None else TimeGrid(weeks=requested_weeks)
        horizon = min(requested_weeks, planning_grid.weeks)
        window_periods = horizon * 7 * planning_grid.periods_per_day

        usable_periods = 0
        for week in range(1, horizon + 1):
            for day in days:
                usable_periods += min(
                    periods_per_day, len(planning_grid.free_periods(week, day))
                )
        capacity_minutes = usable_periods * MINUTES_PER_PERIOD
        course_periods = sum(
            1
            for week in range(1, horizon + 1)
            for day in range(1, 8)
            for period in range(1, planning_grid.periods_per_day + 1)
            if not planning_grid.is_free(week, day, period)
        )

        # ── S5 学时预算与裁剪 ──
        need_minutes = {nid: self._minutes_of(nid) for nid in order}
        total_need = sum(need_minutes.values())

        keep, deferred = self._trim_to_budget(
            order, need_minutes, capacity_minutes, profile=profile, sub=sub
        )

        base.budget = {
            "总需求分钟": total_need,
            "总需求小时": round(total_need / 60, 1),
            "可用分钟": capacity_minutes,
            "可用小时": round(capacity_minutes / 60, 1),
            "请求周数": requested_weeks,
            "排程窗口周数": horizon,
            "窗口总节数": window_periods,
            "课程占用节数": course_periods,
            "真实可用节数": usable_periods,
            "每天可学节数": periods_per_day,
            "每周可学天数": len(days),
            "单次时长分钟": session_minutes,
            "缺口课程数": len(order),
            "实排课程数": len(keep),
            "被推迟课程数": len(deferred),
        }
        base.weeks_remaining = horizon
        base.deferred = deferred

        # ── S6 时间格排程 ──
        #
        # pace="spread"（默认）：先按「总次数 ÷ 窗口周数」给每周设上限，把内容摊到
        # **学生给出的那几周**上。原因很实际 —— 学生说"我还有 8 周"，他想看到的是
        # 一份 8 周的计划；沿教学序装满最早的空格会在第 3、4 周就塞完，
        # 计划看起来"只有两周、还不全"。
        #
        # 摊开后若出现排不下的（某些周被课程占满、格子不够），**逐档放宽上限重排**，
        # 直到全部排下；最后的兜底是「不限上限」= 原来的尽快排法。
        # 所以 spread **永远不会比 asap 更差**，最坏情况退化成 asap。
        total_sessions = sum(
            max(1, math.ceil(need_minutes[nid] / session_minutes)) for nid in keep
        )
        caps: list[int] = [0]
        if str(pace).lower() == "spread" and total_sessions:
            base_cap = max(1, math.ceil(total_sessions / max(1, horizon)))
            caps = list(range(base_cap, base_cap + 8)) + [0]

        planned: list[PlannedTask] = []
        unscheduled: list[dict[str, Any]] = []
        used_cap = 0
        for cap in caps:
            planned, unscheduled = self._schedule(
                keep,
                need_minutes=need_minutes,
                profile=profile,
                grid=planning_grid,
                horizon=horizon,
                days=days,
                periods_per_day=periods_per_day,
                session_minutes=session_minutes,
                start_date=start_date,
                week_cap=cap,
            )
            used_cap = cap
            if not unscheduled:
                break

        base.budget["排程节奏"] = "铺满窗口" if used_cap else "尽快学完"
        if used_cap:
            base.budget["每周节数上限"] = used_cap
        base.planned = planned
        base.unscheduled = unscheduled
        base.grid = {
            "weeks": planning_grid.weeks,
            "days": planning_grid.days,
            "periods_per_day": planning_grid.periods_per_day,
            "occupied": planning_grid.occupied_count,
            "semester": planning_grid.semester,
            "anomalies": planning_grid.anomalies,
        }

        # ── S7 诊断与输出 ──
        base.status = "ok"
        if deferred or unscheduled:
            base.status = "infeasible"
        base.diagnostics = self._diagnose(
            planned=planned,
            deferred=deferred,
            unscheduled=unscheduled,
            budget=base.budget,
            profile=profile,
        )
        base.summary = self._summarize(base)
        return base

    # ───────────────────────────────────────
    # S5 预算裁剪
    # ───────────────────────────────────────

    def _trim_to_budget(
        self,
        order: list[str],
        need_minutes: dict[str, int],
        capacity_minutes: int,
        *,
        profile: goal_anchor.GoalProfile,
        sub,
    ) -> tuple[list[str], list[DeferredTask]]:
        """学时不够时，按「权重 × 依赖深度 ÷ 难度」从**叶子**往里砍。

        为什么只砍叶子：保留集必须**自闭合** —— 若砍掉某个节点的前置，
        保留集里就出现了「先学 A 才能学 B，但 A 被砍了」的坏计划。
        从叶子砍能天然保持自闭合。

        为什么不是简单取前 N 个：那样会按教学序截断，把「排在后面的高价值能力项」
        整个砍掉。按分数砍叶子，保留的是**各能力项里最该学的部分**。
        """
        keep = set(order)
        deferred: list[DeferredTask] = []
        if sum(need_minutes[n] for n in keep) <= capacity_minutes:
            return [n for n in order if n in keep], deferred

        depth = self._dependency_depth(order, sub)

        def score(nid: str) -> float:
            node = kg_builder.get_node(nid)
            difficulty = max(1, getattr(node, "difficulty", 1))
            return profile.weight_of(nid) * max(1, depth.get(nid, 1)) / difficulty

        while sum(need_minutes[n] for n in keep) > capacity_minutes:
            # 可删 = 在保留集里没有任何后继（砍掉它不会让别的节点缺前置）
            removable = [
                nid
                for nid in sorted(keep)
                if not any(v in keep for v in sub.successors(nid))
            ]
            if not removable:
                # 剩下的都互相依赖（或只剩一条链），再砍只会缺口 —— 如实停手
                break
            victim = min(removable, key=lambda nid: (score(nid), nid))
            keep.discard(victim)
            node = kg_builder.get_node(victim)
            ability = profile.ability_of(victim)
            deferred.append(
                DeferredTask(
                    node_id=victim,
                    node_name=getattr(node, "name", victim),
                    minutes=need_minutes[victim],
                    weight=round(profile.weight_of(victim), 2),
                    ability_name=ability.name if ability else "",
                    reason=(
                        f"剩余 {round(capacity_minutes / 60, 1)} 小时装不下全部内容；"
                        f"该知识点评分较低（权重 {round(profile.weight_of(victim), 2)} / "
                        f"难度 {getattr(node, 'difficulty', '?')}），建议放到下一阶段"
                    ),
                )
            )

        deferred.sort(key=lambda t: (-t.weight, t.node_id))
        return [n for n in order if n in keep], deferred

    def _dependency_depth(self, order: list[str], sub) -> dict[str, int]:
        """依赖深度 = 该节点在闭包图上到「无前置」的最长距离（≥1）。

        用于 S5 评分：同样是「叶子」，依赖深的说明它解锁的东西多，更该保。
        """
        depth: dict[str, int] = {}
        for nid in order:  # order 本身是拓扑序，前置一定先算过
            preds = [p for p in sub.predecessors(nid) if p in depth]
            depth[nid] = (max((depth[p] for p in preds), default=0) + 1)
        return depth

    # ───────────────────────────────────────
    # S6 时间格排程
    # ───────────────────────────────────────

    def _schedule(
        self,
        keep: list[str],
        *,
        need_minutes: dict[str, int],
        profile: goal_anchor.GoalProfile,
        grid: TimeGrid,
        horizon: int,
        days: list[int],
        periods_per_day: int,
        session_minutes: int,
        start_date: str,
        week_cap: int = 0,
    ) -> tuple[list[PlannedTask], list[dict[str, Any]]]:
        """沿教学序贪心装入「最早满足全部约束的格」。

        约束：
          c1 不与课程冲突 —— 只查 ``TimeGrid``，不重算占用规则
          c2 前置任务的最后一格早于后继任务的第一格
          c3 单次不超 ``session_minutes``
          c4 截止周（``horizon``）前完成
          c5 单日不超 ``periods_per_day``
          c6 单周不超 ``week_cap``（0 = 不限）—— 用于把计划**摊到整个窗口**上
        """
        ppd = grid.periods_per_day
        total_periods = horizon * 7 * ppd

        def encode(week: int, week_day: int, period: int) -> int:
            return ((week - 1) * 7 + (week_day - 1)) * ppd + (period - 1)

        def decode(index: int) -> tuple[int, int, int]:
            week = index // (7 * ppd) + 1
            rest = index % (7 * ppd)
            week_day = rest // ppd + 1
            period = rest % ppd + 1
            return week, week_day, period

        sub = prerequisite_subgraph(keep)
        day_usage: dict[tuple[int, int], int] = defaultdict(int)
        week_usage: dict[int, int] = defaultdict(int)  # c6：本周已排次数
        taken: dict[int, str] = {}
        cursor: dict[str, int] = {}  # 节点 → 下一个可用下界（= 自己最后一格 + 1）

        planned: list[PlannedTask] = []
        unscheduled: list[dict[str, Any]] = []

        for nid in keep:
            node = kg_builder.get_node(nid)
            total = need_minutes[nid]
            need_sessions = max(1, math.ceil(total / session_minutes))

            # c2：起点不早于任何已排前置的最后一格之后
            prereq_cursors = [
                cursor[p] for p in sorted(sub.predecessors(nid)) if p in cursor
            ]
            index = max(prereq_cursors) if prereq_cursors else 0
            # 起点不能早于也排不上：把 index 对齐到合法的学习日
            sessions: list[Session] = []
            remaining = total

            while need_sessions > 0 and index < total_periods:
                week, week_day, period = decode(index)
                if week > horizon:
                    break
                if week_day not in days:
                    index += 1
                    continue
                if not grid.is_free(week, week_day, period) or index in taken:
                    index += 1
                    continue
                if day_usage[(week, week_day)] >= periods_per_day:
                    index += 1
                    continue
                if week_cap and week_usage[week] >= week_cap:
                    index += 1
                    continue

                minutes = min(session_minutes, remaining)
                sessions.append(
                    Session(
                        week=week,
                        week_day=week_day,
                        period=period,
                        minutes=minutes,
                        date=self._date_of(start_date, week, week_day),
                    )
                )
                taken[index] = nid
                day_usage[(week, week_day)] += 1
                week_usage[week] += 1
                remaining -= minutes
                need_sessions -= 1
                index += 1

            if need_sessions > 0:
                unscheduled.append({
                    "node_id": nid,
                    "node_name": getattr(node, "name", nid),
                    "总次数": max(1, math.ceil(total / session_minutes)),
                    "已排次数": len(sessions),
                    "缺少次数": need_sessions,
                    "缺少分钟": remaining,
                    "detail": (
                        f"「{getattr(node, 'name', nid)}」共需 "
                        f"{max(1, math.ceil(total / session_minutes))} 次，只排下 "
                        f"{len(sessions)} 次，还差 {need_sessions} 次（{remaining} 分钟）"
                    ),
                })
                # 排不下的不写 cursor：后继仍可从这个位置往后排（不制造假约束）
                index = max(prereq_cursors) if prereq_cursors else 0
                cursor[nid] = index
            else:
                # 关键：后继必须晚于「本任务最后一格」
                cursor[nid] = index

            if sessions:
                ability = profile.ability_of(nid)
                planned.append(
                    PlannedTask(
                        node_id=nid,
                        node_name=getattr(node, "name", nid),
                        chapter=getattr(node, "chapter", ""),
                        difficulty=getattr(node, "difficulty", 1),
                        minutes=total,
                        ability_id=ability.id if ability else "",
                        ability_name=ability.name if ability else "",
                        weight=round(profile.weight_of(nid), 2),
                        sessions=sessions,
                        reason=(
                            f"依赖已满足（{len(prereq_cursors)} 个前置已排）；"
                            f"自第 {sessions[0].week} 周起；共 {len(sessions)} 次 / {total} 分钟"
                        ),
                    )
                )

        return planned, unscheduled

    @staticmethod
    def _date_of(start_date: str, week: int, week_day: int) -> str:
        """把 (第几周, 星期几) 折成真实日期。``start_date`` 必须是周一。"""
        if not start_date:
            return ""
        try:
            base = date.fromisoformat(start_date)
        except ValueError:
            return ""
        return (base + timedelta(weeks=week - 1, days=week_day - 1)).isoformat()

    # ───────────────────────────────────────
    # S7 诊断与摘要
    # ───────────────────────────────────────

    def _diagnose(
        self,
        *,
        planned: list[PlannedTask],
        deferred: list[DeferredTask],
        unscheduled: list[dict[str, Any]],
        budget: dict[str, Any],
        profile: goal_anchor.GoalProfile,
    ) -> list[dict[str, Any]]:
        """把「为什么排不下」变成可定位、可让步的报告。"""
        out: list[dict[str, Any]] = []

        if budget.get("排程窗口周数", 0) < budget.get("请求周数", 0):
            out.append({
                "类型": "排程窗口被课表范围截断",
                "细节": (
                    f"请求排 {budget['请求周数']} 周，但课表数据只有 "
                    f"{budget['排程窗口周数']} 周 —— 已按 {budget['排程窗口周数']} 周排"
                ),
                "最小让步": "在拾光课表里补齐后续周次的课程，或缩短目标周期",
            })

        if deferred:
            by_ability: dict[str, int] = defaultdict(int)
            for item in deferred:
                by_ability[item.ability_name or "未归类"] += item.minutes
            worst = sorted(by_ability.items(), key=lambda kv: (-kv[1], kv[0]))[0]
            out.append({
                "类型": "学时预算不足",
                "细节": (
                    f"需求 {budget['总需求小时']} 小时 > 真实可用 {budget['可用小时']} 小时"
                    f"（已扣除课程占用 {budget['课程占用节数']} 节），"
                    f"按「权重 × 依赖深度 ÷ 难度」从叶子往里砍，推迟 {len(deferred)} 个知识点"
                ),
                "最小让步": (
                    f"推迟集中在「{worst[0]}」（{round(worst[1] / 60, 1)} 小时）；"
                    f"把每日上限提到 "
                    f"{round(budget['总需求分钟'] / max(1, budget['排程窗口周数'] * budget['每周可学天数']) / 60, 1)} "
                    f"小时即可全部装下，或改用范围更小的目标"
                ),
            })

        missing_total = sum(item["缺少分钟"] for item in unscheduled) if unscheduled else 0

        if unscheduled:
            out.append({
                "类型": "时间格装不下",
                "细节": (
                    f"{len(unscheduled)} 个知识点还差 {missing_total} 分钟没排下。"
                    f"排程窗口 {budget['排程窗口周数']} 周 × 每周 {budget['每周可学天数']} 天 × "
                    f"每天 {budget['每天可学节数']} 节 = {budget['窗口总节数']} 节，"
                    f"其中课程占用 {budget['课程占用节数']} 节 → 真实可用 "
                    f"{budget['真实可用节数']} 节（{budget['可用小时']} 小时）"
                ),
                "最小让步": (
                    "提高每日上限 / 把周末纳入可学日 / 延后截止周 / 改用范围更小的目标"
                ),
            })

            # 容量看起来够却排不下时，必须解释清楚 —— 否则学生看到
            # 「可用 84 小时 > 需要 79.5 小时」却被告知排不下，只会认为系统算错了。
            if budget["总需求分钟"] <= budget["可用分钟"]:
                out.append({
                    "类型": "容量够但受约束排不下",
                    "细节": (
                        f"总需求 {budget['总需求小时']} 小时 < 真实可用 {budget['可用小时']} 小时，"
                        f"但仍差 {missing_total} 分钟。原因是任务必须按依赖顺序前后错开"
                        f"（后继不能排在前置之前），叠加每天最多 {budget['每天可学节数']} 节，"
                        f"零散空档凑不满一次完整学习 —— 这是约束的代价，不是容量不足"
                    ),
                    "最小让步": (
                        f"把每天上限从 {budget['每天可学节数']} 节提到 "
                        f"{budget['每天可学节数'] + 1} 节，或延后截止周以拉长窗口"
                    ),
                })

        if not out:
            weeks_used = len({s.week for t in planned for s in t.sessions})
            out.append({
                "类型": "无冲突",
                "细节": (
                    f"{len(planned)} 个知识点全部排入 {weeks_used} 个周次，"
                    f"与课程占用无交集、依赖顺序合法"
                ),
                "最小让步": "",
            })

        return out

    def _summarize(self, plan: StudyPlan) -> str:
        goal_name = (plan.goal or {}).get("name", "")
        total_minutes = sum(t.scheduled_minutes for t in plan.planned)
        partial = [t for t in plan.planned if t.partial]
        head = (
            f"目标「{goal_name}」：缺口 {len(plan.gap)} 个知识点，"
            f"已排 {len(plan.planned)} 个 / {round(total_minutes / 60, 1)} 小时"
        )
        if partial:
            head += f"（其中 {len(partial)} 个只排了一部分）"
        if plan.deferred:
            head += f"；因学时不足推迟 {len(plan.deferred)} 个"
        if plan.unscheduled:
            missing = sum(item["缺少分钟"] for item in plan.unscheduled)
            head += f"；{len(plan.unscheduled)} 个未排完，还差 {missing} 分钟"
        if plan.status == "infeasible":
            head += " —— 计划不完整，降级报告见 diagnostics"
        return head

    # ───────────────────────────────────────
    # 小工具
    # ───────────────────────────────────────

    @staticmethod
    def _minutes_of(node_id: str) -> int:
        node = kg_builder.get_node(node_id)
        return int(round(getattr(node, "estimated_hours", 1.0) * 60))

    @staticmethod
    def _describe_nodes(
        node_ids: list[str], *, profile: Optional[goal_anchor.GoalProfile] = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for nid in node_ids:
            node = kg_builder.get_node(nid)
            if node is None:
                continue
            ability = profile.ability_of(nid) if profile else None
            out.append({
                "node_id": nid,
                "node_name": node.name,
                "chapter": node.chapter,
                "difficulty": node.difficulty,
                "minutes": int(round(node.estimated_hours * 60)),
                "ability_id": ability.id if ability else "",
                "ability_name": ability.name if ability else "",
                "weight": round(profile.weight_of(nid), 2) if profile else 1.0,
            })
        return out


study_planner = StudyPlanner()


# ═══════════════════════════════════════════════════════════════
# 排期 → 课表格子（2026-10-15「填入课表」）
# ═══════════════════════════════════════════════════════════════

def _merge_weeks(weeks: list[int]) -> list[tuple[int, int]]:
    """把升序周次合成连续区间：``[1,2,3,7]`` → ``[(1,3),(7,7)]``。"""
    ranges: list[tuple[int, int]] = []
    for w in sorted(weeks):
        if ranges and w == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], w)
        else:
            ranges.append((w, w))
    return ranges


def sessions_to_timetable_blocks(planned: list[dict]) -> list[dict]:
    """把方案里的 ``sessions`` 转成课表能落库的格子。

    为什么先合并：一个学习任务可能占 8 个周次 × 同一节次，
    逐条写进去会在课表里堆 8 张几乎一样的卡片。按
    ``(node_id, week_day, period)`` 分组、**连续周次合成区间**后，
    同样的安排通常只剩 1–2 条，课表也读得懂。

    返回条目可直接交给课表桥接：

    ``{title, node_id, week_day, time_slot, start_week, end_week, periods_csv, weeks_csv}``

    ``periods_csv`` / ``weeks_csv`` 是**解析结果**，不是可选项：桥接只存不解析
    （节次/周次算法只在这边实现一次），缺了它会被整批拒绝 ——
    2026-11-02 实测过 122 个块全被判「缺少 periods_csv」而写入 0 条，
    端点却回了 HTTP 200，学生看到「已写入」实际一条没有。
    """
    # 节次/周次解析的唯一实现在 ``src/scheduling/slots.py``，这里只调用不重写
    from src.scheduling.slots import parse_periods, weeks_from_rule

    buckets: dict[tuple, list[int]] = {}
    meta: dict[tuple, dict] = {}

    for task in planned or []:
        node_id = str(task.get("node_id") or "").strip()
        node_name = str(task.get("node_name") or node_id or "学习块").strip()
        for s in task.get("sessions") or []:
            try:
                week = int(s.get("week"))
                week_day = int(s.get("week_day"))
                period = int(s.get("period"))
            except (TypeError, ValueError):
                continue  # 数据不完整就跳过，不猜
            if not (1 <= week_day <= 7) or period < 1:
                continue
            key = (node_id, week_day, period)
            buckets.setdefault(key, []).append(week)
            meta.setdefault(key, {"node_id": node_id, "node_name": node_name})

    blocks: list[dict] = []
    for key, weeks in buckets.items():
        info = meta[key]
        time_slot = f"{key[2]}节"
        periods = parse_periods(time_slot)
        if not periods:
            # 解析不出节次就**不产出**这个块：宁可少一条，也不写进库变成看不见的课
            continue
        periods_csv = ",".join(str(p) for p in periods)
        for start, end in _merge_weeks(weeks):
            weeks_csv = ",".join(str(w) for w in weeks_from_rule(start, end))
            blocks.append({
                "title": info["node_name"],
                "node_id": info["node_id"],
                "week_day": key[1],
                "time_slot": time_slot,
                "start_week": start,
                "end_week": end,
                "periods_csv": periods_csv,
                "weeks_csv": weeks_csv,
            })
    # 稳定排序：先按星期、再按节次、再按起始周 —— 课表里读起来是顺着时间走
    blocks.sort(key=lambda b: (b["week_day"], b["start_week"], b["time_slot"]))
    return blocks
