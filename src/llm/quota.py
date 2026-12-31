"""大模型调用额度 —— 给"公开演示"这件事的成本兜底（2026-10-14 P5-E）。

## 为什么需要它

公网演示版带了一个**真实的 DeepSeek Key**。链接一旦被转发出去，任何拿到它的人
都能触发调用，而在此之前**额度消耗没有任何上界** —— 这是"带 Key 演示"唯一的
真实成本风险，也是本次要堵的口子。

## 三条口径（每条都有理由，不是随手定的）

**① 计费点是"真要发请求给大模型"那一刻，不按端点计数。**

按端点计数要维护一份"哪些端点会花钱"的清单，而那份清单**一定会漂移**
（新增一个调用 LLM 的端点、或某个端点改成不走模型，没人会记得回来改它）。
钱是按**调用**花的，所以就在调用处记账：`LLMClient._get_async_client()`。

一个请求调了两次模型（主任务 + 结果评估），就记两次 —— 那正是它真实的成本。

**② 只对"从公网来的请求"生效。**

判定依据是客户端 IP 是否落在**回环地址**。本机调用（离线脚本、本地浏览器、
单测）不计入 —— 那是操作者自己在用自己的额度。限额要防的是
"链接被转发出去之后"，不是防自己。

**③ 两层额度：单 IP（小时 / 天）+ 全站（天）。**

单 IP 的额度防"一个来源猛刷"，但它**可以被换 IP 绕过**；因此真正的成本上界是
全站的每日上限 —— 那条换 IP 也绕不过去。两层都要有，缺一层就不成立。

## 不做什么

* **不搞令牌桶 / 漏桶的花样**：调用量级是"每天几百次"，固定窗口足够，
  复杂机制只会带来难查的边界行为。
* **额度耗尽时不"降级成不调模型"**：那会让界面显示一个**没经过模型的结果**，
  属于静默降级 —— 本项目明令禁止。到点就是到点，明确报错。

## 与"目标达成评估"的关系

评估器也走大模型，所以它也计入额度。额度耗尽时评估失败 → `result_validator`
返回"无法判定"并写「未经验证」（见 2026-10-14 P5-B 的三态改造）。
两处改动是配套的：**宁可说没验证过，也不给一个乐观的假结论。**
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque
from dataclasses import dataclass

from loguru import logger

_HOUR = 3600
_DAY = 86400


@dataclass(frozen=True)
class Decision:
    """一次额度判定的结果。"""

    allowed: bool
    #: 撞到的是哪一层：``per_hour`` / ``per_day`` / ``global``；放行时为空串
    scope: str = ""
    #: 建议等待秒数（回填 HTTP ``Retry-After``）
    retry_after: int = 0
    #: 面向用户的说明（**直接可以显示给学生看**，不要让它变成一句英文异常）
    detail: str = ""


class QuotaExceeded(RuntimeError):
    """额度耗尽。由 ``/api`` 的异常处理器转成 429。"""

    def __init__(self, decision: Decision):
        super().__init__(decision.detail)
        self.decision = decision


def _is_local(ip: str) -> bool:
    """是否本机来源。

    **没有 IP 也算本机** —— 离线脚本、单测、后台任务本来就没有请求上下文，
    它们不该被"公网流量"的额度管住。
    解析不出来的值按**外部**处理（保守）：宁可多记一次，也不要因为解析失败而漏记。
    """
    if not ip:
        return True
    try:
        return ipaddress.ip_address(ip.strip()).is_loopback
    except ValueError:
        return False


def _prune(bucket: deque[float], now: float) -> None:
    while bucket and bucket[0] <= now - _DAY:
        bucket.popleft()


def _count_within(bucket: deque[float], now: float, window: int) -> int:
    """桶内最近 ``window`` 秒的条数（deque 按时间升序，从右往左数到过期为止）。"""
    n = 0
    for stamp in reversed(bucket):
        if stamp <= now - window:
            break
        n += 1
    return n


def _wait_until_free(bucket: deque[float], now: float, window: int) -> int:
    """等到最早那条记录滑出窗口要几秒。"""
    if not bucket:
        return 0
    return max(1, int(window - (now - bucket[0])) + 1)


class LlmQuota:
    """进程内额度计数器（按来源 IP + 全站两层）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._per_ip: dict[str, deque[float]] = {}
        self._global: deque[float] = deque()

    # ── 内部 ──

    @staticmethod
    def _limits() -> tuple[int, int, int]:
        from src.config import settings  # noqa: PLC0415

        return (
            int(settings.llm_quota_per_hour),
            int(settings.llm_quota_per_day),
            int(settings.llm_quota_global_per_day),
        )

    def _evaluate(self, ip: str, *, consume: bool) -> Decision:
        from src.config import settings  # noqa: PLC0415

        if not settings.llm_quota_enabled:
            return Decision(True)
        if _is_local(ip):
            return Decision(True)

        per_hour, per_day, global_per_day = self._limits()
        now = time.time()

        with self._lock:
            bucket = self._per_ip.setdefault(ip, deque())
            _prune(bucket, now)
            _prune(self._global, now)

            # 单 IP · 小时
            if per_hour > 0 and _count_within(bucket, now, _HOUR) >= per_hour:
                wait = _wait_until_free(bucket, now, _HOUR)
                return Decision(
                    False,
                    "per_hour",
                    retry_after=wait,
                    detail=(
                        f"本小时的大模型调用额度已用完（上限 {per_hour} 次）。"
                        f"请在约 {max(1, wait // 60)} 分钟后重试。"
                    ),
                )

            # 单 IP · 天
            if per_day > 0 and len(bucket) >= per_day:
                wait = _wait_until_free(bucket, now, _DAY)
                return Decision(
                    False,
                    "per_day",
                    retry_after=wait,
                    detail=(
                        f"今天的大模型调用额度已用完（上限 {per_day} 次）。"
                        f"请在约 {max(1, wait // 3600)} 小时后重试。"
                    ),
                )

            # 全站 · 天（换 IP 也绕不过的成本上界）
            if global_per_day > 0 and len(self._global) >= global_per_day:
                wait = _wait_until_free(self._global, now, _DAY)
                return Decision(
                    False,
                    "global",
                    retry_after=wait,
                    detail=(
                        "演示版的大模型额度今天已用尽（全站上限），"
                        "生成类功能暂停到明天。其余功能不受影响。"
                    ),
                )

            if consume:
                bucket.append(now)
                self._global.append(now)

        return Decision(True)

    # ── 对外 ──

    def peek(self, ip: str) -> Decision:
        """只查不记 —— 给入口做**快速失败**用（拿到干净的 429，而不是跑到一半才炸）。"""
        return self._evaluate(ip, consume=False)

    def consume(self, ip: str) -> Decision:
        """记账一次调用。被拒时**不**计数（拒绝本身不花钱）。"""
        return self._evaluate(ip, consume=True)

    def check_and_consume(self, ip: str) -> None:
        """调用前用：被拒直接抛 :class:`QuotaExceeded`。"""
        decision = self.consume(ip)
        if not decision.allowed:
            logger.warning(f"🚧 大模型额度耗尽（{decision.scope}，来源 {ip or '未知'}）")
            raise QuotaExceeded(decision)

    def snapshot(self) -> dict[str, object]:
        """当前用量快照（诊断用；不含任何可识别个人的信息，只有计数）。"""
        now = time.time()
        per_hour, per_day, global_per_day = self._limits()
        with self._lock:
            return {
                "sources": len(self._per_ip),
                "global_last_day": _count_within(self._global, now, _DAY),
                "limit_per_hour": per_hour,
                "limit_per_day": per_day,
                "limit_global_per_day": global_per_day,
            }

    def reset(self) -> None:
        """清空计数（测试用）。"""
        with self._lock:
            self._per_ip.clear()
            self._global.clear()


#: 全局单例
quota = LlmQuota()
