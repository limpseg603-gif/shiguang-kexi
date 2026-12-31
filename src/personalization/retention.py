"""连续保留率 R(t) —— 亮点二的第一层（2026-09-21，P4-6）。

## 为什么需要它

项目的两处现状都是**滞后**的：

1. ``PaceTracker.check_pace()`` 用「掌握率折算出的学生周次」与「课程周次」比大小 ——
   拿的是**代理指标**。实测能看出它有多粗：掌握 18/20（90%）会被判「落后 1 周」。
2. ``EbbinghausScheduler`` 是**离散间隔调度**（``[1,2,4,7,15,30]`` 天 + 按得分上下调档），
   它只回答「下次什么时候复习」，**没有连续保留率估计**。模块内部那段遗忘估算还是
   **分段线性**的（``forgot_factor = days / 30``，再乘一个 0.7 的折扣）—— 形状是直的，
   而遗忘实际是指数衰减。补上 R(t) 之后，预警与优先级才有统一的量纲可用。

本模块补上连续保留率：

    R(t) = exp(−Δt / S)

其中 ``S`` 是**记忆稳定度**（单位：天），由起始掌握度与历次复习得分估计 ——
复习得好 S 增长，忘得多 S 回退。``Δt`` 是距上次接触（复习或首次学习）的时间。

## 与艾宾浩斯离散间隔的关系：并存，不替代

* 离散间隔负责「**什么时候提醒我**」—— 这是产品行为，学生已经习惯了这套节奏；
* ``R(t)`` 负责「**现在还剩多少**」—— 这是度量，用于事前预警与复习优先级排序。

两者读同一份 ``KnowledgeMemory``，各自计算，**互不改写**。这样引入新模型不会
悄悄改变学生的复习提醒时间（那会让人以为系统出问题了）。

## 模型的三个约定

1. **S 有下界**（``MIN_STABILITY``）。否则一次失败复习会把 S 压向 0，此后 R(t) 永远接近 0，
   学生再怎么复习都推不上去 —— 这是最伤人的失败模式。
2. **起始掌握度影响初始稳定度**：学得扎实的知识点本来就忘得慢。
3. **全部确定性**：同样的历史必须给出同样的 R(t)，否则它无法被自动断言
   （计划不可复现的教训 —— 见 ``knowledge_graph/sequencing.py`` 的 D5）。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

# ── 模型参数（集中在此，便于日后按真实数据校准）──

#: 稳定度下界（天）。低于它 R(t) 会在任何复习后都仍然接近 0，形成「怎么学都推不动」的假象。
MIN_STABILITY = 1.0
#: :data:`MIN_STABILITY` 的别名，供外部读取当前取值。
MAX_STABILITY = 365.0
#: 起始掌握度 = 0.5 时的初始稳定度（天）。指数遗忘下，1.5 天 ≈ 保留率降到 0.51。
BASE_STABILITY = 1.5
#: 复习得分 ≥ 0.8 时的稳定度增益（乘法）。一次好复习大致把「能记住多久」翻倍。
GAIN_HIGH = 1.9
#: 复习得分 ∈ [0.5, 0.8) 时的增益 —— 只小幅巩固。
GAIN_MID = 1.15
#: 复习得分 < 0.5 时的衰减（乘法）。忘得多说明原来的 S 估高了。
PENALTY_LOW = 0.55
#: 默认目标保留率：保留率降到它以下就该复习了（0.9 约等于「隔天复习」的直觉）。
TARGET_RETENTION = 0.9
#: 视为「有遗忘风险」的保留率阈值
AT_RISK_RETENTION = 0.6


def _parse(moment: Any) -> Optional[datetime]:
    if moment is None:
        return None
    if isinstance(moment, datetime):
        return moment
    text = str(moment).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def last_contact_at(memory: Any) -> Optional[datetime]:
    """上一次「接触」这个知识点的时间：优先最近复习，否则首次学习。"""
    return _parse(getattr(memory, "last_reviewed_at", None)) or _parse(
        getattr(memory, "first_learned_at", None)
    )


def stability(memory: Any) -> float:
    """记忆稳定度 ``S``（天）。

    由**起始掌握度**与**历次复习得分**估计：好复习让 S 变大（记得更久），
    差复习让 S 变小（原来估高了）。带下界与上界，避免极端历史把模型推到不可用。
    """
    mastery_start = float(getattr(memory, "mastery_start", 0.5) or 0.5)
    s = BASE_STABILITY * (0.5 + max(0.0, min(1.0, mastery_start)))

    for item in getattr(memory, "review_history", []) or []:
        score = float(item.get("score", 0.5))
        if score >= 0.8:
            s *= GAIN_HIGH
        elif score >= 0.5:
            s *= GAIN_MID
        else:
            s *= PENALTY_LOW

    return max(MIN_STABILITY, min(MAX_STABILITY, s))


def elapsed_days(memory: Any, at: Optional[datetime] = None) -> float:
    """距上次接触已过多少天（不足一天按小数计）。没有时间戳时返回 0。"""
    moment = last_contact_at(memory)
    if moment is None:
        return 0.0
    now = at or datetime.now()
    return max(0.0, (now - moment).total_seconds() / 86400.0)


def retention(memory: Any, at: Optional[datetime] = None) -> float:
    """当前保留率 ``R(t) ∈ (0, 1]``。

    ``t = 0`` 时恒为 1.0（刚接触过）；随时间指数衰减，永不为 0（但会极小）。
    """
    t = elapsed_days(memory, at)
    s = stability(memory)
    if s <= 0:
        return 0.0
    value = math.exp(-t / s)
    # 夹到 (0, 1]：浮点误差不该让调用方看到 1.0000000000000002
    return max(1e-9, min(1.0, value))


def days_until(memory: Any, target: float = TARGET_RETENTION) -> float:
    """距保留率跌破 ``target`` 还有多少天（已跌破则为负）。

    由 ``exp(−Δt/S) = target`` 反解：``Δt = −S·ln(target)``。
    """
    if not 0 < target < 1:
        raise ValueError("目标保留率必须在 (0, 1) 之间")
    horizon = -stability(memory) * math.log(target)
    return horizon - elapsed_days(memory)


def due_at(memory: Any, target: float = TARGET_RETENTION) -> Optional[datetime]:
    """保留率将跌破 ``target`` 的时刻（用于「该复习了」的预测）。"""
    moment = last_contact_at(memory)
    if moment is None:
        return None
    return moment + timedelta(days=-stability(memory) * math.log(target))


def is_due(memory: Any, at: Optional[datetime] = None, target: float = TARGET_RETENTION) -> bool:
    return retention(memory, at) < target


def priority(memory: Any, at: Optional[datetime] = None, weight: float = 1.0) -> float:
    """复习优先级 = ``(1 − R) × 权重``。

    快忘光的、且重要的知识点排前面。权重由调用方给（例如学习方案里的能力项权重），
    本模块不猜。
    """
    return round((1.0 - retention(memory, at)) * max(0.0, weight), 6)


def rank(
    memories: Iterable[Any],
    at: Optional[datetime] = None,
    weights: Optional[dict[str, float]] = None,
) -> list[dict[str, Any]]:
    """按优先级排复习队列（降序）。

    平局用 ``node_id`` 字典序 —— 与项目的确定性约定一致，跨进程结果一致。
    """
    weights = weights or {}
    now = at or datetime.now()
    rows = []
    for mem in memories:
        node_id = getattr(mem, "node_id", "")
        r = retention(mem, now)
        rows.append({
            "node_id": node_id,
            "node_name": getattr(mem, "node_name", node_id),
            "retention": round(r, 4),
            "stability_days": round(stability(mem), 2),
            "elapsed_days": round(elapsed_days(mem, now), 2),
            "weight": round(float(weights.get(node_id, 1.0)), 3),
            "priority": priority(mem, now, weights.get(node_id, 1.0)),
            "days_until_due": round(days_until(mem), 2),
            "at_risk": r < AT_RISK_RETENTION,
        })
    rows.sort(key=lambda row: (-row["priority"], row["node_id"]))
    return rows


def explain(memory: Any, at: Optional[datetime] = None) -> dict[str, Any]:
    """把 R(t) 的来龙去脉摊开 —— 结论要能追溯到具体输入项。

    「为什么判断我会忘」必须答得出来，否则预警只是个数字。
    """
    now = at or datetime.now()
    history = list(getattr(memory, "review_history", []) or [])
    scores = [round(float(h.get("score", 0.5)), 3) for h in history]
    return {
        "node_id": getattr(memory, "node_id", ""),
        "node_name": getattr(memory, "node_name", ""),
        "retention": round(retention(memory, now), 4),
        "stability_days": round(stability(memory), 2),
        "elapsed_days": round(elapsed_days(memory, now), 2),
        "mastery_start": float(getattr(memory, "mastery_start", 0.5) or 0.5),
        "review_count": len(history),
        "review_scores": scores,
        "formula": "R(t) = exp(-Δt / S)",
        "trace": (
            f"起始掌握度 {float(getattr(memory, 'mastery_start', 0.5) or 0.5):.2f} → "
            f"初始稳定度 {BASE_STABILITY * (0.5 + float(getattr(memory, 'mastery_start', 0.5) or 0.5)):.2f} 天；"
            f"经 {len(history)} 次复习（得分 {scores or '无'}）后 S = {stability(memory):.2f} 天；"
            f"距上次接触 {elapsed_days(memory, now):.2f} 天 → R = {retention(memory, now):.3f}"
        ),
    }


__all__ = [
    "MIN_STABILITY", "BASE_STABILITY", "TARGET_RETENTION", "AT_RISK_RETENTION",
    "stability", "retention", "elapsed_days", "days_until", "due_at", "is_due",
    "priority", "rank", "explain", "last_contact_at",
]
