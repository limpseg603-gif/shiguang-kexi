"""事前预警 —— 在截止日**之前**算出缺口（2026-09-21，P4-6 / 亮点二）。

## 要回答的问题

一句话：**按当前的学习速度，到截止周我还差多少学时？**

现有判断都是滞后的：``PaceTracker.check_pace()`` 拿「掌握率折算的周次」比大小
（代理指标，且只在落后之后才发现）；作业只有「完成 / 未完成」，没有「按当前速度
来不来得及」。本模块把**保留率衰减**与**任务推进速度**统一到同一个量纲（学时）上。

## 「速度」从哪里来（涵尊 2026-09-21 定的优先级链）

速度是这件事的可信度所在，所以来源必须明确、**且如实标注**：

| 优先级 | 来源 | 说明 |
|---|---|---|
| ① **C 学习会话记录** | ``data/learning_sessions.json`` | 最准：直接记「这次学了多久」。属**辅助**能力，有则优先。写入端在 ``study_session.py``，且时长由**服务端计时 + 内容门槛**保证真实性 |
| ② **A 复习行为代理** | ``ebbinghaus`` 的复习时间戳 | 真实行为，但只反映复习、样本稀疏；按「学习事件 × 折算时长」估 |
| ③ **B 学生自填** | 调用方传 ``self_reported_hours_per_week`` | 主观但直接；无任何行为数据时的兜底 |

三级都没有 → 返回 ``insufficient_data`` 并**说明缺什么**，绝不猜一个速度充数
（本项目已明令禁止静默降级：宁可说"数据不足"，也不能给一个编出来的预测）。

## 每个数字都要能回到它的输入

``trace`` 逐项列出：速度怎么来的、缺口学时怎么算的、作业占用怎么估的、
以及最终判定依据。亮点二的要求是「预测结论必须能追溯到具体输入项」——
做不到这一点，预警就只是个吓人的数字。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from types import SimpleNamespace

from src.personalization import study_session
from src.personalization.study_session import record_session


def load_sessions() -> list[dict[str, Any]]:
    """读取学习会话记录；文件损坏时返回空并**不中断预警**。

    预警是只读消费方：凭据文件坏了该报错，但学习记录坏了不该把整条
    预警链路炸掉 —— 记成「没有会话数据」即可，速度来源会如实退到下一级。
    """
    try:
        return study_session.load_sessions()
    except study_session.StudySessionError as exc:
        from loguru import logger

        logger.warning(f"学习记录文件读取失败，按无数据处理：{exc}")
        return []

#: 学习会话记录（C）—— 读写端已迁到 ``study_session.py``（时长真实性判定要在
#: 那一侧做：门槛、服务端计时、单日上限）。这里保留同名引用，让既有调用方与
#: 测试的导入路径不变。
SESSIONS_FILE = study_session.SESSIONS_FILE
#: 一个「学习事件」折算多少分钟（A 的来源只有复习时间戳，用它估时长）
REVIEW_EVENT_MINUTES = 30
#: 作业务占用学时的默认单件估计（作业清单里没有时长字段，只能估 —— 所以必须标注）
DEFAULT_ASSIGNMENT_MINUTES = 90
#: 速度估计的回顾窗口（天）
SPEED_WINDOW_DAYS = 21
#: R(t) 快照最多展开多少个知识点（按优先级取前 N，截断要如实计数）
RETENTION_TOP_N = 20


@dataclass
class SpeedEstimate:
    """学习速度估计（每周学时）及其**来源**。"""

    hours_per_week: float = 0.0
    source: str = "none"          # sessions | reviews | self_report | none
    confidence: str = "none"      # high | medium | low | none
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.source != "none" and self.hours_per_week > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hours_per_week": round(self.hours_per_week, 2),
            "source": self.source,
            "confidence": self.confidence,
            "detail": self.detail,
        }


# ═══════════════════════════════════════
# C：学习会话记录（辅助来源，但有则最准）
# ═══════════════════════════════════════
#
# 读写实现已迁到 ``study_session.py``（那里才做时长真实性判定：服务端计时、
# 内容相关门槛、单日上限）。这里**再导出**同名函数，既让既有调用方不用改，
# 也让「学习会话记录」只有一个写入端 —— 否则真实性校验会被绕过。


def _sum_minutes_within(sessions: list[dict], *, since: datetime) -> float:
    total = 0.0
    for item in sessions:
        try:
            moment = datetime.fromisoformat(str(item.get("at") or ""))
        except ValueError:
            continue
        if moment >= since:
            total += float(item.get("minutes") or 0)
    return total


# ═══════════════════════════════════════
# 速度估计（C → A → B）
# ═══════════════════════════════════════


def estimate_speed(
    *,
    sessions: Optional[list[dict]] = None,
    review_timestamps: Optional[list[str]] = None,
    self_reported_hours_per_week: Optional[float] = None,
    at: Optional[datetime] = None,
    window_days: int = SPEED_WINDOW_DAYS,
) -> SpeedEstimate:
    """按 C → A → B 的顺序估速度。都不行就如实说不。

    Args:
        sessions: 学习会话记录（``[{at, minutes}]``）；``None`` 表示去读文件。
        review_timestamps: 复习时间戳（A 的原料）。
        self_reported_hours_per_week: 学生自填的每周可学时长（B 的原料）。
    """
    now = at or datetime.now()
    since = now - timedelta(days=window_days)
    weeks = max(window_days / 7.0, 1e-9)

    # ── C：学习会话记录 ──
    rows = load_sessions() if sessions is None else list(sessions)
    minutes = _sum_minutes_within(rows, since=since)
    if minutes > 0:
        per_week = minutes / 60.0 / weeks
        return SpeedEstimate(
            hours_per_week=per_week,
            source="sessions",
            confidence="high",
            detail=(
                f"近 {window_days} 天有 {len([r for r in rows if _within(r, since)])} 次学习记录，"
                f"合计 {round(minutes / 60, 1)} 小时 → 每周约 {round(per_week, 2)} 小时"
            ),
        )

    # ── A：复习行为代理 ──
    stamps = [
        moment
        for moment in (_parse_iso(t) for t in (review_timestamps or []))
        if moment is not None and moment >= since
    ]
    if stamps:
        # 用「学习事件数 × 单次折算时长」估 —— 明确标注这是推算而非实测
        per_week = len(stamps) * REVIEW_EVENT_MINUTES / 60.0 / weeks
        return SpeedEstimate(
            hours_per_week=per_week,
            source="reviews",
            confidence="medium",
            detail=(
                f"近 {window_days} 天有 {len(stamps)} 次复习行为，"
                f"按每次约 {REVIEW_EVENT_MINUTES} 分钟折算 → 每周约 {round(per_week, 2)} 小时"
                f"（**由复习行为推算，不是实测学习时长**）"
            ),
        )

    # ── B：学生自填 ──
    if self_reported_hours_per_week and self_reported_hours_per_week > 0:
        value = float(self_reported_hours_per_week)
        return SpeedEstimate(
            hours_per_week=value,
            source="self_report",
            confidence="low",
            detail=f"使用你填写的每周可学时长 {value} 小时（**自报数据，未经行为验证**）",
        )

    return SpeedEstimate(
        source="none",
        confidence="none",
        detail=(
            f"没有可用的速度数据：近 {window_days} 天既没有学习记录、也没有复习行为，"
            f"你也没有填写每周可学时长 —— 无法给出「按当前速度」的预测"
        ),
    )


def _parse_iso(text: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(text or ""))
    except ValueError:
        return None


def _within(row: dict, since: datetime) -> bool:
    moment = _parse_iso(row.get("at"))
    return moment is not None and moment >= since


# ═══════════════════════════════════════
# 预警
# ═══════════════════════════════════════


@dataclass
class RiskForecast:
    status: str = "ok"                 # ok | insufficient_data
    verdict: str = ""                  # on_track | tight | at_risk | insufficient_data
    weeks_remaining: int = 0
    hours_needed: float = 0.0          # 知识缺口学时（来自学习方案预算，不重算）
    hours_for_assignments: float = 0.0  # 作业占用学时（估算，标注）
    hours_available: float = 0.0       # 窗口内真实可用学时（已扣课程占用）
    hours_can_do: float = 0.0          # 按当前速度能学多少
    shortfall_hours: float = 0.0       # 缺口（正数=来不及）
    weeks_needed: float = 0.0          # 按当前速度需要几周
    delay_weeks: float = 0.0           # 会晚几周
    speed: SpeedEstimate = field(default_factory=SpeedEstimate)
    retention: dict[str, Any] = field(default_factory=dict)  # R(t) 快照（与速度独立）
    trace: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "verdict": self.verdict,
            "weeks_remaining": self.weeks_remaining,
            "hours_needed": round(self.hours_needed, 1),
            "hours_for_assignments": round(self.hours_for_assignments, 1),
            "hours_available": round(self.hours_available, 1),
            "hours_can_do": round(self.hours_can_do, 1),
            "shortfall_hours": round(self.shortfall_hours, 1),
            "weeks_needed": round(self.weeks_needed, 1),
            "delay_weeks": round(self.delay_weeks, 1),
            "speed": self.speed.to_dict(),
            "retention": self.retention,
            "trace": self.trace,
            "notes": self.notes,
            "summary": self.summary,
        }


def forecast(
    *,
    goal_text: str = "",
    goal_id: str = "",
    mastery: Optional[dict[str, float]] = None,
    weeks_remaining: int = 8,
    hours_per_day: float = 2.0,
    grid: Any = None,
    assignments: Optional[list[dict]] = None,
    self_reported_hours_per_week: Optional[float] = None,
    review_timestamps: Optional[list[str]] = None,
    sessions: Optional[list[dict]] = None,
    memories: Optional[list[Any]] = None,
    at: Optional[datetime] = None,
) -> RiskForecast:
    """按当前速度预测缺口。

    知识缺口学时**直接取学习方案的预算**（``study_planner``），不在这里重算 ——
    重算必然与计划漂移（P4 定的规矩：一份算法只有一处实现）。
    """
    from src.personalization.study_planner import study_planner

    at = at or datetime.now()
    plan = study_planner.plan(
        goal_text=goal_text, goal_id=goal_id, mastery=mastery or {},
        weeks_remaining=weeks_remaining, hours_per_day=hours_per_day, grid=grid,
    )

    result = RiskForecast(weeks_remaining=plan.weeks_remaining)

    # ── R(t) 记忆保留率：与「速度」相互独立，算不出速度也照样要给出 ──
    mems = memories if memories is not None else _collect_memories()
    result.retention = retention_snapshot(mems, at=at)
    if mems:
        result.trace.append({
            "项": "记忆保留率 R(t)",
            "值": (
                f"均值 {result.retention['mean_retention']}，"
                f"最低 {result.retention['min_retention']}，"
                f"有遗忘风险 {result.retention['at_risk']} 个"
            ),
            "来源": (
                "exp(-Δt/S) 连续保留率模型（retention.py，按优先级取前 "
                f"{RETENTION_TOP_N} 个）"
            ),
        })
        # 这条是**口径说明**（度量 vs 产品行为），不是故障提示 —— 放在 notes 里
        # 是为了随报告一起下发；界面直接展示，所以不带任何标记符号。
        result.notes.append(
            "记忆保留率 R(t) 是度量值，与艾宾浩斯复习提醒（产品行为）并存、互不改写"
        )

    result.trace.append({
        "项": "知识缺口学时",
        "值": round(plan.budget.get("总需求分钟", 0) / 60, 1),
        "来源": "study_planner 的预算（同一个求解器，不重算）",
    })

    if plan.status == "need_goal":
        result.status = "insufficient_data"
        result.verdict = "insufficient_data"
        result.summary = "需要先确定学习目标 —— 没有目标就谈不上截止期与缺口"
        return result

    if plan.status == "already_mastered":
        result.verdict = "on_track"
        result.summary = "这个目标涉及的知识点都已掌握，无需预警"
        return result

    # ── 作业占用（估算，必须标注）──
    pending = [a for a in (assignments or []) if not a.get("completed")]
    assignment_minutes = len(pending) * DEFAULT_ASSIGNMENT_MINUTES
    result.hours_for_assignments = assignment_minutes / 60.0
    if pending:
        result.trace.append({
            "项": "作业占用学时",
            "值": round(result.hours_for_assignments, 1),
            "来源": (
                f"{len(pending)} 项未完成作业 × 每项约 {DEFAULT_ASSIGNMENT_MINUTES} 分钟"
                f"（作业清单无时长字段，此为**估算**）"
            ),
        })
        result.notes.append(
            f"作业学时按每项 {DEFAULT_ASSIGNMENT_MINUTES} 分钟估算 —— "
            f"作业清单里没有实际时长，这一项是估的"
        )

    result.hours_needed = plan.budget.get("总需求分钟", 0) / 60.0
    result.hours_available = plan.budget.get("可用分钟", 0) / 60.0
    result.trace.append({
        "项": "窗口内真实可用学时",
        "值": round(result.hours_available, 1),
        "来源": (
            f"{plan.budget.get('排程窗口周数')} 周 × 每周 {plan.budget.get('每周可学天数')} 天 × "
            f"每天 {plan.budget.get('每天可学节数')} 节，已扣课程占用 "
            f"{plan.budget.get('课程占用节数')} 节"
        ),
    })

    # ── 速度 → 能学多少 ──
    # 三个来源都可注入（测试要能脱离真实记忆数据；生产走默认读取）
    review_stamps = (
        review_timestamps if review_timestamps is not None else _collect_review_timestamps()
    )
    speed = estimate_speed(
        sessions=sessions,
        review_timestamps=review_stamps,
        self_reported_hours_per_week=self_reported_hours_per_week,
        at=at,
    )
    result.speed = speed
    result.trace.append({
        "项": "学习速度",
        "值": round(speed.hours_per_week, 2),
        "来源": f"{speed.source}（{speed.detail}）",
    })

    if not speed.ok:
        result.status = "insufficient_data"
        result.verdict = "insufficient_data"
        result.summary = (
            f"算不出预警：{speed.detail}。"
            f"目标本身需要约 {round(result.hours_needed, 1)} 小时"
            f"（窗口内可用 {round(result.hours_available, 1)} 小时）"
        )
        result.notes.append("没有速度数据时**不猜** —— 请提供每周可学时长，或先积累一些学习记录")
        return result

    result.hours_can_do = speed.hours_per_week * result.weeks_remaining
    total_need = result.hours_needed + result.hours_for_assignments
    result.shortfall_hours = total_need - min(result.hours_available, result.hours_can_do)
    result.weeks_needed = total_need / speed.hours_per_week if speed.hours_per_week else 0.0
    result.delay_weeks = max(0.0, result.weeks_needed - result.weeks_remaining)

    if result.shortfall_hours <= 0:
        result.verdict = "on_track"
    elif result.shortfall_hours <= max(1.0, total_need * 0.2):
        result.verdict = "tight"
    else:
        result.verdict = "at_risk"

    result.trace.append({
        "项": "按当前速度可完成",
        "值": round(result.hours_can_do, 1),
        "来源": f"{round(speed.hours_per_week, 2)} 小时/周 × {result.weeks_remaining} 周",
    })
    result.trace.append({
        "项": "判定",
        "值": result.verdict,
        "来源": (
            f"总需求 {round(total_need, 1)} 小时 − min(可用 {round(result.hours_available, 1)}, "
            f"能学 {round(result.hours_can_do, 1)}) = 缺口 {round(result.shortfall_hours, 1)} 小时"
        ),
    })

    result.summary = _summarize(result, total_need)
    return result


def _collect_review_timestamps() -> list[str]:
    """从复习记忆里取全部「学习事件」时间戳（A 的原料）。"""
    try:
        from src.personalization.memory_scheduler import ebbinghaus
    except Exception:  # noqa: BLE001 — 记忆模块不可用不该让预警崩掉
        return []
    return ebbinghaus.all_learning_timestamps()


def _collect_memories() -> list[Any]:
    """从记忆存储取全部知识点记忆（R(t) 的原料）。"""
    try:
        from src.personalization.memory_scheduler import ebbinghaus
    except Exception:  # noqa: BLE001
        return []
    out: list[Any] = []
    for node_id, entry in ebbinghaus.snapshot().items():
        if not isinstance(entry, dict):
            continue
        out.append(SimpleNamespace(
            node_id=node_id,
            node_name=str(entry.get("node_name") or node_id),
            first_learned_at=entry.get("first_learned_at"),
            last_reviewed_at=entry.get("last_reviewed_at"),
            mastery_start=entry.get("mastery_start", 0.5),
            review_history=entry.get("review_history") or [],
        ))
    return out


# ═══════════════════════════════════════
# 连续保留率 R(t) 快照
# ═══════════════════════════════════════


def retention_snapshot(memories: list[Any], at: Optional[datetime] = None) -> dict[str, Any]:
    """把全体知识点的 R(t) 汇成一份快照（预警与学情页共用）。

    * 计算委托给 ``retention.rank``（单一来源，不重算模型）；
    * 空记忆**不编造**：count=0 且说明原因，不用 0 冒充「全忘了」；
    * 超出 ``RETENTION_TOP_N`` 的按优先级截断，但 ``truncated`` 如实计数。
    """
    from src.personalization import retention as rt

    now = at or datetime.now()
    total = len(memories or [])
    if total == 0:
        return {
            "count": 0,
            "points": [],
            "truncated": 0,
            "mean_retention": 0.0,
            "min_retention": 0.0,
            "at_risk": 0,
            "at_risk_threshold": rt.AT_RISK_RETENTION,
            "next_due_days": None,
            "note": (
                "还没有可估计的记忆：只有真正学过（并产生学习记录）的知识点 "
                "才有 R(t)，现在无从估计"
            ),
            "formula": "R(t) = exp(-Δt / S)",
        }

    rows = rt.rank(list(memories), at=now)
    retentions = [row["retention"] for row in rows]
    due_days = [row["days_until_due"] for row in rows if row["days_until_due"] is not None]
    at_risk = sum(1 for row in rows if row["at_risk"])
    return {
        "count": total,
        "points": rows[:RETENTION_TOP_N],
        "truncated": max(0, total - RETENTION_TOP_N),
        "mean_retention": round(sum(retentions) / len(retentions), 4),
        "min_retention": min(retentions),
        "at_risk": at_risk,
        "at_risk_threshold": rt.AT_RISK_RETENTION,
        "next_due_days": round(min(due_days), 2) if due_days else None,
        "note": f"{total} 个知识点按复习优先级排序（快忘光的在前）",
        "formula": "R(t) = exp(-Δt / S)",
    }


def _summarize(result: RiskForecast, total_need: float) -> str:
    """把结论压成一句话 —— **算式必须在字面上闭合**。

    缺口取「排程上限」与「按当前速度可学」的**较小者**。只报前者会让学生
    算不明白：排程上限 84 小时 > 需求 79.5 小时，怎么还缺 70 小时？
    容量是课程表给出的天花板，速度是行为数据反映的实际爬升率，两个约束
    不能混为一谈，所以两个数都要出现在同一句里。
    """
    head = (
        f"总需求 {round(total_need, 1)} 小时（知识点 {round(result.hours_needed, 1)}"
        f" + 作业 {round(result.hours_for_assignments, 1)}）"
    )
    capacity = (
        f"{result.weeks_remaining} 周排程上限 {round(result.hours_available, 1)} 小时，"
        f"按当前速度（每周 {round(result.speed.hours_per_week, 2)} 小时）"
        f"能学 {round(result.hours_can_do, 1)} 小时"
    )
    if result.verdict == "on_track":
        return f"{head}；{capacity} —— 来得及"
    tail = (
        f"；需要 {round(result.weeks_needed, 1)} 周，"
        f"比剩余 {result.weeks_remaining} 周晚 {round(result.delay_weeks, 1)} 周，"
        f"缺 {round(result.shortfall_hours, 1)} 小时"
    )
    return (
        head
        + "；"
        + capacity
        + ("，偏紧" if result.verdict == "tight" else "，来不及")
        + tail
    )
