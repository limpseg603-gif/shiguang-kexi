"""学习会话的「真实性」判定（P4-6）。

## 为什么需要这一层

「我学完了」按钮把学习时长从**代理指标**升级成**实测数据** —— 它同时
也把这项数据变成一个可以随手点的按钮。点一下就能给自己的掌握度加分、
还能拉高预警里的「学习速度」，那预警算出来的数字就失去了意义。
所以这个功能从设计上就不能信任客户端：

**三条不肯让步的规则**

1. **只信服务端时钟**。``elapsed = now − started_at``，两个时刻都由服务端落盘。
   客户端**没有**「我学了 90 分钟」这个输入项 —— 不是去校验它，而是根本
   不需要它。这样「改写请求体来刷时长」这条路连入口都不存在。
2. **门槛看内容，不看学生**。图谱里知识点规模差 6 倍（0.5–3.0 小时），
   用同一个固定门槛要么卡住小知识点（学 20 分钟就够了却要求 45 分钟），
   要么放过大知识点（学 5 分钟就记一次）。所以门槛由 ``estimated_hours`` 推导。
3. **没到门槛不记账**。不是「记下来但打个折」，而是**不写这条记录** ——
   否则速度估计会被一堆几分钟的会话稀释，预警反而更不准。

## 门槛分档（启发式，不是研究结论）

| 知识点学时 | 单次预期 | 最小可信时长 |
|---|---|---|
| 0.5 h | 30 分钟 | **15 分钟** |
| 1.0 h | 60 分钟 | **30 分钟** |
| ≥1.5 h | 90 分钟（封顶） | **45 分钟** |

推导式：``预期 = clamp(学时 × 60, 20, 90)``，``门槛 = max(10, 预期 × 0.5)``。
封顶 90 分钟是因为**一次坐下来学完一个 3 小时的知识点不现实** ——
一个知识点会被拆成多次会话，门槛只管「这一次算不算数」。

## 三道闸（哪道真正起作用）

* **单日同节点上限** ``max(60, 预期 × 2)`` 分钟：超出部分截断 ——
  防「开着页面挂机刷时长」。
* **跨度上限** ``预期 × 3`` 分钟：一次会话的跨度不能超过这个值。
  ⚠️ **诚实说明**：按当前参数，``跨度上限`` 恒**宽于**日上限
  （``3e > max(60, 2e)`` 恒成立），所以跨天会话最终记的是日上限，
  这道闸是被日上限支配的。保留它不是为了现在生效，而是为了**将来放宽
  日上限时这条约束不会跟着一起消失** —— 否则「晚上开始、第二天点结束」
  会立刻变成可以按 24 小时记账。
* **冷却 3 分钟**：防「结束 → 立刻开始 → 立刻结束」的连点循环。

这三道闸都是**截断或拒绝**，且一律如实回报（``capped`` / ``daily_cap``），
不静默吞掉学生的真实投入。跨天会话的原始流逝时长仍然如实保留在
``elapsed_minutes`` 里 —— 截断的是记账值，不是事实。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

#: 绝对地板 —— 不管知识点多小，低于这个时长都不算一次学习
FLOOR_MINUTES = 10.0
#: 单次预期的下界（知识点再小，一次坐下来也得学 20 分钟）
EXPECTED_MIN_MINUTES = 20.0
#: 单次预期的上界（一次坐下来学完 90 分钟已是常人的上限）
EXPECTED_MAX_MINUTES = 90.0
#: 门槛 = 单次预期 × 这个比例
CREDIBLE_RATIO = 0.5
#: 单次会话的跨度上限 = 单次预期 × 这个倍数。
#: 注意：按当前参数它恒宽于单日上限（见模块 docstring），属于**放宽日上限时
#: 的兜底**，不是当前生效的那道闸 —— 不要在文档里把它写成「防跨天挂机」的主闸。
SPAN_CAP_RATIO = 3.0
#: 单日同节点上限的下界（分钟）
DAILY_CAP_MIN_MINUTES = 60.0
#: 两次会话之间的最小间隔（分钟）
COOLDOWN_MINUTES = 3.0


@dataclass(frozen=True)
class Guard:
    """某个知识点的时长闸门参数。"""

    node_id: str
    node_name: str
    estimated_hours: float
    expected_minutes: float
    required_minutes: float
    daily_cap_minutes: float
    span_cap_minutes: float

    @property
    def basis(self) -> str:
        """门槛依据的一句话说明（兜底学时也要如实出现在这里）。"""
        return (
            f"「{self.node_name}」预计 {self.estimated_hours} 小时学完，"
            f"单次建议 {round(self.expected_minutes)} 分钟，"
            f"至少 {round(self.required_minutes)} 分钟才算一次有效学习"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "estimated_hours": self.estimated_hours,
            "expected_minutes": round(self.expected_minutes, 1),
            "required_minutes": round(self.required_minutes, 1),
            "daily_cap_minutes": round(self.daily_cap_minutes, 1),
            "span_cap_minutes": round(self.span_cap_minutes, 1),
            "basis": self.basis,
        }


@dataclass(frozen=True)
class Verdict:
    """一次会话的判定结果。"""

    accepted: bool
    minutes: float              #: 实际记账时长（可能被截断）
    elapsed_minutes: float      #: 服务端量到的真实流逝
    required_minutes: float
    shortfall_minutes: float    #: 还差多少才算一次有效学习
    capped: bool                #: 是否被单日/跨度上限截断
    keep_pending: bool          #: 判定后是否保留「进行中」会话
    level: str                  #: ok | capped | too_short | daily_cap
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "level": self.level,
            "minutes": round(self.minutes, 1),
            "elapsed_minutes": round(self.elapsed_minutes, 1),
            "required_minutes": round(self.required_minutes, 1),
            "shortfall_minutes": round(self.shortfall_minutes, 1),
            "capped": self.capped,
            "keep_pending": self.keep_pending,
            "reason": self.reason,
        }


def guard_for(
    node_id: str, node_name: str = "", estimated_hours: float = 1.0
) -> Guard:
    """由知识点的预计学时推出时长闸门参数。

    学时缺失或非法时按 1.0 小时兜底 —— 兜底值要**写在返回值里**（``basis``），
    不能让界面以为这是图谱给的数字。
    """
    try:
        hours = float(estimated_hours)
    except (TypeError, ValueError):
        hours = 0.0
    if hours <= 0:
        hours = 1.0

    expected = min(max(hours * 60.0, EXPECTED_MIN_MINUTES), EXPECTED_MAX_MINUTES)
    return Guard(
        node_id=node_id,
        node_name=node_name or node_id,
        estimated_hours=round(hours, 2),
        expected_minutes=expected,
        required_minutes=max(FLOOR_MINUTES, expected * CREDIBLE_RATIO),
        daily_cap_minutes=max(DAILY_CAP_MIN_MINUTES, expected * 2.0),
        span_cap_minutes=expected * SPAN_CAP_RATIO,
    )


def cooldown_remaining(minutes_since_last_end: Optional[float]) -> float:
    """距离上次会话结束还剩多少分钟冷却（返回 0 表示可以开始）。

    参数用「距今多少分钟」而不是时刻，是为了让这条规则**可被直接测试**
    （不必构造时区与时钟）；时刻到分钟的换算留给调用方。
    """
    if minutes_since_last_end is None:
        return 0.0
    return max(0.0, COOLDOWN_MINUTES - float(minutes_since_last_end))


def evaluate(
    *,
    guard: Guard,
    elapsed_minutes: float,
    minutes_today: float = 0.0,
) -> Verdict:
    """判定一次会话能不能记账、记多少。

    Args:
        guard: 该知识点的闸门参数。
        elapsed_minutes: 服务端量到的流逝时长（分钟）。
        minutes_today: 今天**已被接受**的该知识点时长（用于单日上限）。
    """
    elapsed = max(0.0, float(elapsed_minutes))

    # ── 闸 1：没到门槛不记账 ──
    if elapsed < guard.required_minutes:
        shortfall = guard.required_minutes - elapsed
        return Verdict(
            accepted=False,
            minutes=0.0,
            elapsed_minutes=elapsed,
            required_minutes=guard.required_minutes,
            shortfall_minutes=shortfall,
            capped=False,
            keep_pending=True,  # 保留会话：接着学，到时长再点
            level="too_short",
            reason=(
                f"这次记到 {round(elapsed)} 分钟，还差 {round(shortfall)} 分钟才算一次"
                f"有效学习 —— 「{guard.node_name}」预计 {guard.estimated_hours} 小时，"
                f"单次建议 {round(guard.expected_minutes)} 分钟。"
                f"页面不用关，继续学完再点一次即可。"
            ),
        )

    # ── 闸 2：跨度上限（防「晚上开始、第二天才点结束」）──
    capped = False
    minutes = elapsed
    if minutes > guard.span_cap_minutes:
        minutes = guard.span_cap_minutes
        capped = True

    # ── 闸 3：单日同节点上限（防挂机）──
    allowed = guard.daily_cap_minutes - max(0.0, float(minutes_today))
    if allowed <= 0:
        return Verdict(
            accepted=False,
            minutes=0.0,
            elapsed_minutes=elapsed,
            required_minutes=guard.required_minutes,
            shortfall_minutes=0.0,
            capped=False,
            keep_pending=False,  # 今天到此为止，留着会话也没用
            level="daily_cap",
            reason=(
                f"今天「{guard.node_name}」已记满 {round(guard.daily_cap_minutes)} 分钟"
                f"（单日上限，防挂机）。这次的 {round(elapsed)} 分钟不再重复计入 —— "
                f"明天继续，或者换个知识点。"
            ),
        )
    if minutes > allowed:
        minutes = allowed
        capped = True

    if capped:
        reason = (
            f"记 {round(minutes)} 分钟（本次实际停留 {round(elapsed)} 分钟，已按上限截断）。"
        )
    else:
        reason = f"记 {round(minutes)} 分钟，达到「{guard.node_name}」的最小可信时长。"
    return Verdict(
        accepted=True,
        minutes=minutes,
        elapsed_minutes=elapsed,
        required_minutes=guard.required_minutes,
        shortfall_minutes=0.0,
        capped=capped,
        keep_pending=False,
        level="capped" if capped else "ok",
        reason=reason,
    )


def completion_score(*, minutes: float, guard: Guard) -> float:
    """把「学了一次」折成掌握度证据的得分。

    **刻意不给高分**：时长只是「投入」，不是「学会了」。所以：
      * 达到单次预期 → 0.7（"学过一遍，未经验证"）
      * 只达到最小门槛 → 0.6

    0.7 这个上限低于「一次满分自测」，也低于系统允许的掌握度上限 0.98 ——
    学生要证明掌握，得靠复习得分或作业成绩，不能靠坐够时间。
    """
    if guard.expected_minutes <= 0:
        return 0.6
    return 0.7 if minutes >= guard.expected_minutes else 0.6
