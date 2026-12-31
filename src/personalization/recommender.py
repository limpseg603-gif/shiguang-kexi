"""推荐编排（P5 + P6）—— 把「先学哪一块」和「这块怎么学」编成一份**可溯源**的清单。

## 依据规范（`docs/技术亮点方案_v2.md` 支撑项）

> 每条课程/方法推荐给出「命中哪个能力缺口 → 时长/难度/前置要求匹配度 → 为什么推荐你」
> 三段式依据。保留为**全站设计原则**，不单独计为亮点。

本模块就是把这句话落成结构：``evidence`` 字段固定为三段
（``缺口命中`` / ``匹配度`` / ``结论``），每一段都必须是**已经算出来的真实数**，
而不是文案。

## 与既有 `recommend_path` 的区别

| | 旧 `recommend_path` | 本模块 |
|---|---|---|
| 依据 | 无（丢给大模型「用鼓励的语气推荐」） | 三段式，每个数字可回指 |
| 结果 | 每次不同 | 确定性排序，可断言 |
| 代价 | 每次调用耗额度 | 纯本地计算，零额度 |
| 数据 | 不用 | 复用 P4 缺口 + P4-6 掌握度/保留率信号 |

## 三条纪律

1. **可溯源**：每条单元推荐里的节点必须**真实存在于图谱**（有断言），
   指不回真实节点的推荐不出。
2. **如实降级**：没有缺口 / 没有目标 / 课表取不到 —— 都**照实说**，不编内容凑数。
3. **不越界**：不推荐外部资源（无法保证不编造），不判断「这周讲到第几章」
   （项目没有教学进度数据源）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from loguru import logger

from src.knowledge_graph.builder import kg_builder
from src.personalization import method_library
from src.personalization.method_library import MethodMatch
from src.personalization.study_planner import study_planner
from src.personalization.study_units import (
    MASTERY_THRESHOLD,
    StudyUnit,
    load_course_topics,
    units_from_gap,
)


@dataclass
class UnitRecommendation:
    """一个单元的推荐：单元本身 + 方法 + 三段式依据 + 它在学习方案里的位置。"""

    unit: StudyUnit
    methods: list[MethodMatch] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    plan_position: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit.to_dict(),
            "methods": [m.to_dict() for m in self.methods],
            "evidence": self.evidence,
            # 「先动哪一块」（本页）与「排在哪一周」（学习方案页）说的是同一件事，
            # 所以位置信息必须来自**同一次** plan 计算 —— 见 _plan_position 的说明。
            "plan_position": self.plan_position,
        }


class RecommenderError(RuntimeError):
    """推荐编排失败。"""


def _unit_features(unit: StudyUnit, mastery: dict[str, float]) -> dict[str, Any]:
    """单元的可计算特征 —— 方法匹配的唯一输入（不许有"感觉"成分）。"""
    tags: set[str] = set()
    decaying = 0
    for node in unit.nodes:
        nid = str(node.get("node_id"))
        node_obj = kg_builder.get_node(nid)
        if node_obj is not None:
            tags |= {str(t) for t in (node_obj.tags or [])}
        value = float(mastery.get(nid, 0.0) or 0.0)
        # 「学过但没掌握」：有掌握度痕迹（>0）却没过线 —— 这才是"会忘"的信号，
        # 而完全没学过的知识点谈不上"遗忘"
        if 0.0 < value < MASTERY_THRESHOLD:
            decaying += 1
    return {
        "chapter": unit.chapter,
        "avg_difficulty": unit.avg_difficulty,
        "node_count": unit.node_count,
        "total_minutes": unit.total_minutes,
        "tags": sorted(tags),
        "has_decaying": decaying > 0,
    }


def _assert_traceable(unit: StudyUnit) -> None:
    """每条推荐必须能指回**真实存在**的缺口节点。

    这条防的是「推荐里出现一个图谱里没有的知识点」—— 学生按它去学，会扑空。
    """
    if not unit.nodes:
        raise RecommenderError(f"单元「{unit.chapter}」没有任何知识点明细 —— 不出这条推荐")
    for node in unit.nodes:
        nid = str(node.get("node_id") or "")
        if not nid or kg_builder.get_node(nid) is None:
            raise RecommenderError(
                f"单元「{unit.chapter}」引用了图谱里不存在的知识点 {nid!r} —— 不出这条推荐"
            )


def _evidence(unit: StudyUnit, methods: list[MethodMatch], features: dict) -> dict[str, Any]:
    """三段式依据 —— 每一段都必须是已算出的真实数。"""
    scale = "大" if unit.total_minutes >= 600 else ("中" if unit.total_minutes >= 240 else "小")
    hit = {
        "章节": unit.chapter,
        "缺口知识点数": unit.node_count,
        "缺口学时": round(unit.total_minutes / 60, 1),
        # 键名保持简短 —— 它是界面模板里的引用名，长了容易写错
        "加权学时": round(unit.priority, 1),
        "加权学时含义": "Σ(权重×学时)，权重来自目标画像",
        "覆盖能力项": unit.abilities,
        "知识点明细": [
            {"node_id": n.get("node_id"), "node_name": n.get("node_name"),
             "难度": n.get("difficulty"), "学时": round(int(n.get("minutes") or 0) / 60, 1)}
            for n in unit.nodes
        ],
    }
    fitness = {
        "前置是否就绪": unit.ready,
        "未就绪的前置数": unit.missing_node_count,
        "未就绪前置所在章节": unit.missing_chapters,
        "单元平均难度": unit.avg_difficulty,
        "规模": scale,
        "有学过但没掌握的知识点": features.get("has_decaying", False),
        "方法命中项": [m.name for m in methods],
    }
    # 第③段：把前两段串成人话 —— 只复述已算出的数，不引入新信息
    bits = [f"它是你「{unit.chapter}」上 {unit.node_count} 个知识点、"
            f"{round(unit.total_minutes / 60, 1)} 学时的缺口"]
    if unit.abilities:
        bits.append("属于目标里的「" + "、".join(unit.abilities) + "」")
    if unit.ready:
        bits.append("前置已经就绪，现在就能动")
    else:
        bits.append(
            f"但得先补 {unit.missing_node_count} 个前置"
            + (f"（在 {'、'.join(unit.missing_chapters)}）" if unit.missing_chapters else "")
        )
    if unit.courses_checked:
        if unit.courses:
            names = "、".join(f"《{c['course_name']}》" for c in unit.courses)
            bits.append(f"你课表里的 {names} 覆盖这一章")
        else:
            bits.append("课表里没有直接对应这一章的课")
    else:
        bits.append("课表这次没读到，所以这条不含课表关系")
    if methods:
        bits.append("推荐方法：" + "、".join(m.name for m in methods))
    else:
        bits.append("没有找到契合的学习方法（宁缺毋滥，不硬凑）")
    return {"缺口命中": hit, "匹配度": fitness, "结论": "；".join(bits) + "。"}


def _plan_position(plan: Any, unit: StudyUnit) -> dict[str, Any]:
    """这个单元在**同一次算出的**学习方案里排在哪儿。

    刻意从传入的 ``plan`` 取值，而不是自己再调一次 ``study_planner.plan()``：
    两处各算一遍，只要掌握度或课表在两次调用之间变动过，学生就会看到
    「推荐页说第 3 周、方案页说第 5 周」这种自相矛盾的画面 —— 而两个页面
    讲的是**同一个单元**。取同一次计算的结果是这里唯一能保证一致的做法。
    """
    scheduled = {t.node_id: t for t in plan.planned}
    deferred_ids = {t.node_id for t in plan.deferred}
    unscheduled_ids = {u.get("node_id") for u in plan.unscheduled}

    weeks: list[int] = []
    sessions = 0
    minutes = 0
    placed = 0
    for node in unit.nodes:
        task = scheduled.get(node.get("node_id"))
        if task is None:
            continue
        placed += 1
        sessions += len(task.sessions)
        minutes += task.scheduled_minutes
        weeks.extend(s.week for s in task.sessions)

    total = len(unit.nodes)
    held = sum(1 for n in unit.nodes if n.get("node_id") in deferred_ids)
    unfitted = sum(1 for n in unit.nodes if n.get("node_id") in unscheduled_ids)

    # 一个都没排进去 —— 如实说，并且分清是「学时不够」还是「格子不够」：
    # 两者的补救办法完全不同（加时长 vs 换时间/延后截止）。
    if not weeks:
        reasons = []
        if held:
            reasons.append(f"{held} 个因学时预算不足被推迟")
        if unfitted:
            reasons.append(f"{unfitted} 个装不进时间格")
        return {
            "scheduled": False,
            "node_count": total,
            "message": (
                f"这个单元的 {total} 个知识点都没排进计划"
                + ("（" + "、".join(reasons) + "）" if reasons else "")
            ),
        }

    first, last = min(weeks), max(weeks)
    span = f"第 {first} 周" if first == last else f"第 {first}–{last} 周"
    message = f"{span}，共 {sessions} 次 / {round(minutes / 60, 1)} 小时"
    if placed < total:
        extra = []
        if held:
            extra.append(f"{held} 个因学时不足推迟")
        if unfitted:
            extra.append(f"{unfitted} 个装不进时间格")
        message += (
            f"（{total} 个知识点中 {placed} 个排进去了"
            + ("；" + "、".join(extra) if extra else "")
            + "）"
        )

    return {
        "scheduled": True,
        "first_week": first,
        "last_week": last,
        "session_count": sessions,
        "minutes": minutes,
        "hours": round(minutes / 60, 1),
        "node_count": total,
        "placed_node_count": placed,
        "message": message,
    }


def build_recommendations(
    *,
    goal_text: str = "",
    goal_id: str = "",
    mastery: Optional[dict[str, float]] = None,
    weeks_remaining: int = 8,
    hours_per_day: float = 2.0,
    courses: Optional[list[dict[str, Any]]] = None,
    courses_checked: bool = True,
    grid: Any = None,
    methods: Optional[list[method_library.Method]] = None,
    limit_per_unit: int = 2,
    max_units: int = 0,
) -> dict[str, Any]:
    """生成推荐清单。

    Args:
        courses: 课表课程清单（真实）。``None`` = 没读到课表。
        courses_checked: 是否真的查过课表 —— 与 ``courses`` 分开，是为了区分
            「课表可用但没有对应课」与「课表压根没读到」这两种完全不同的情况。
        grid: 课表时间格（``TimeGrid``）。**必须与学习方案端点用同一份** ——
            否则两处算出的周次会对不上，而它们描述的是同一个单元。
        max_units: 只返回前 N 个单元（0 = 全部）。
    """
    mastery = mastery or {}

    plan = study_planner.plan(
        goal_text=goal_text,
        goal_id=goal_id,
        mastery=mastery,
        weeks_remaining=weeks_remaining,
        hours_per_day=hours_per_day,
        grid=grid,
    )
    base: dict[str, Any] = {
        "status": plan.status,
        "goal": plan.goal,
        "goal_match": plan.goal_match,
        "gap_count": len(plan.gap),
        "units": [],
        "courses_checked": courses_checked,
        "data_sources": {
            "缺口": "study_planner（P4）",
            "掌握度": "调用方传入" if mastery else "空（未提供掌握度）",
            "课表": "已读取" if courses_checked else "未读到",
            "方法库": "data/methods/*.yaml",
        },
        "notes": [],
    }

    if plan.status == "need_goal":
        base["notes"].append(
            "没能从你的描述里认出目标 —— 请从候选目标里选一个，或直接说「数据结构期末」这类说法。"
        )
        return base
    if not plan.gap:
        base["notes"].append("当前目标下没有缺口（已掌握或目标下无待学知识点），因此没有推荐。")
        base["summary"] = "没有需要推荐的内容"
        return base

    topics = load_course_topics()
    # 方法库只读一次 —— 每个单元各读一遍盘没有意义
    library = method_library.load_methods() if methods is None else methods
    units = units_from_gap(
        plan.gap, mastery=mastery, courses=courses, topics=topics
    )

    out: list[UnitRecommendation] = []
    for unit in units:
        _assert_traceable(unit)
        features = _unit_features(unit, mastery)
        hits = method_library.match(
            features, methods=library, limit=limit_per_unit
        )
        out.append(UnitRecommendation(
            unit=unit,
            methods=hits,
            evidence=_evidence(unit, hits, features),
            plan_position=_plan_position(plan, unit),
        ))

    if not courses_checked:
        base["notes"].append(
            "这次没读到你的课表，所以推荐里不含「对应哪门课」——"
            "不是「没有对应课」，两者不是一回事。"
        )
    base["units"] = [r.to_dict() for r in out]
    base["ready_count"] = sum(1 for u in units if u.ready)
    base["blocked_count"] = sum(1 for u in units if not u.ready)
    base["total"] = len(units)
    base["summary"] = (
        f"{len(units)} 个学习单元（现在就能开始 {base['ready_count']} 个 / "
        f"要先补前置 {base['blocked_count']} 个），共 {len(plan.gap)} 个知识点缺口"
    )
    if max_units:
        base["units"] = base["units"][:max_units]
    logger.info(f"🧭 推荐生成：{base['summary']}")
    return base
