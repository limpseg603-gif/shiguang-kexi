"""审批门控 —— 人类在环（Human-in-the-loop）的唯一入口。

## 为什么需要它

智能体能直接改动学生自己的数据（把课程写进课表、往学习通上传内容）。
这类动作**不可撤销**或代价很高，因此必须停下来等人点头。本模块就是那个
「停下来」的地方：编排器在每一步执行前问 ``needs_approval``，需要则
``create_request`` 生成待办单并暂停执行。

## 状态全在进程内

``_pending`` / ``_history`` 都是进程级字典与列表 —— 与 ``quota`` 同一类设计。
好处是零外部依赖、重启即清空（不会有「上周的待办单今天还在」）；
代价是**多进程部署下不共享**，这一点在单进程发布形态下不构成问题，
故保持简单。

## 过期语义

待办单带 ``expires_at``：超过 ``settings.approval_timeout`` 后
``get_pending()`` 不再返回它，``decide()`` 也拒绝接受（抛 ``ValueError``）。
理由：学生半夜看到的审批卡片，第二天早上点「同意」时，执行现场早已不在，
批准了也没法续跑 —— 与其假装成功，不如明确告知已过期。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Optional

from loguru import logger

from src.config import settings
from src.llm.schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResult,
    PlanStep,
    SkillCategory,
)

__all__ = ["ApprovalGate", "approval_gate"]


class ApprovalGate:
    """审批门控：发起、查询、决策。"""

    def __init__(self) -> None:
        #: request_id → ApprovalRequest
        self._pending: dict[str, ApprovalRequest] = {}
        #: 按时间先后追加的结论留痕
        self._history: list[ApprovalResult] = []

    # ── 判定 ──

    @staticmethod
    def needs_approval(step: PlanStep) -> bool:
        """该步骤是否需要人工审批。

        判定依据按优先级：
        1. ``settings.auto_approve``（开发模式）→ 一律不需要；
        2. 技能自带 ``requires_approval`` → 需要（这是「必须人工确认」的语义）；
        3. 分类为 ``CHAOXING_WRITE`` → 需要（兜底：即便技能没标记）；
        4. 步骤级 ``requires_approval`` → 需要。

        注意：这里只说「需要审批」，**不决定**是否立即暂停 ——
        只读类步骤在 ``auto_approve_readonly`` 下由编排器放行。
        """
        if settings.auto_approve:
            return False
        if step.skill_category == SkillCategory.CHAOXING_WRITE:
            return True
        if step.requires_approval:
            return True
        try:
            from src.harness.skill_registry import skill_registry

            skill = skill_registry.get(step.skill_id)
        except Exception:  # noqa: BLE001 - 注册表异常不该让门控失效
            skill = None
        return bool(skill is not None and getattr(skill, "requires_approval", False))

    # ── 发起 ──

    def create_request(self, plan_id: str, step: PlanStep) -> ApprovalRequest:
        """为某一步生成待审批请求。"""
        now = datetime.now()
        request = ApprovalRequest(
            request_id=f"apr_{uuid.uuid4().hex[:12]}",
            plan_id=plan_id or "",
            step_id=int(step.step_id or 0),
            skill_id=step.skill_id or "",
            action=step.action or "",
            description=step.description or "",
            skill_category=(
                step.skill_category.value
                if isinstance(step.skill_category, SkillCategory)
                else str(step.skill_category or "")
            ),
            impact=self._impact_of(step),
            status="pending",
            created_at=now,
            expires_at=now + timedelta(seconds=int(settings.approval_timeout)),
        )
        self._pending[request.request_id] = request
        logger.info(
            f"审批请求已创建 {request.request_id}：计划 {plan_id} 步骤 "
            f"{request.step_id}（{request.skill_id}）"
        )
        return request

    @staticmethod
    def _impact_of(step: PlanStep) -> str:
        """把「这一步会改动什么」写成人话。

        审批卡片上只显示技能 id 的话，用户没法判断该不该点同意 ——
        这等于把审批做成形式。这里按动作类型给出可核对的说明。
        """
        action = (step.action or "").strip()
        desc = (step.description or "").strip() or step.skill_id
        if action == "import_courses":
            return f"{desc}：会把课程写入你自己的拾光课表（可在课表页删除，属可撤销改动）"
        if action in ("upload_content", "publish_assignment", "post_announcement"):
            return f"{desc}：会向学习通提交内容，提交后不可撤回"
        if action in ("study_plan_apply", "apply_plan"):
            return f"{desc}：会把学习安排写进你的课表空闲格（可用撤销接口清除）"
        return f"{desc}：将执行写操作 {step.skill_id or action or '(未命名)'}，可能改动你的数据"

    # ── 查询 ──

    def _expired(self, request: ApprovalRequest, now: Optional[datetime] = None) -> bool:
        if request.expires_at is None:
            return False
        return (now or datetime.now()) > request.expires_at

    def get_pending(self) -> list[ApprovalRequest]:
        """未过期的待审批请求（按创建时间升序）。"""
        now = datetime.now()
        alive = [r for r in self._pending.values() if not self._expired(r, now)]
        return sorted(alive, key=lambda r: r.created_at)

    def get_expired(self) -> list[ApprovalRequest]:
        """已过期、但仍留在 ``_pending`` 里的请求（按创建时间升序）。

        为什么要有这个查询：``get_pending()`` 把过期项过滤掉了，若没有对应
        的「过期」出口，**过期就是静默消失** —— 学生刷新待审批列表看到 0 条，
        既不知道卡片曾经存在过，也不知道为什么点不了。那与本模块「与其假装
        成功，不如明确告知已过期」的承诺正好相反（2026-11-03 实测：
        过期后 ``GET /api/approval/pending`` 回 ``{"count": 0, "requests": []}``，
        零痕迹）。

        这些请求**不再可决策**（``decide()`` 会拒绝并抛错），仅用于如实上报。
        """
        now = datetime.now()
        return sorted(
            (r for r in self._pending.values() if self._expired(r, now)),
            key=lambda r: r.created_at,
        )

    def get_history(self, limit: Optional[int] = None) -> list[ApprovalResult]:
        """审批历史（最近的在最后；``limit`` 取最近 N 条）。"""
        if limit is None or limit <= 0:
            return list(self._history)
        return list(self._history[-int(limit):])

    def get_request(self, request_id: str) -> Optional[ApprovalRequest]:
        """按 id 取待审批请求（诊断 / 续跑用）。"""
        return self._pending.get(request_id)

    # ── 决策 ──

    def decide(
        self,
        request_id: str,
        decision: ApprovalDecision | str,
        feedback: Optional[str] = None,
    ) -> ApprovalResult:
        """记录审批结论。

        Raises:
            ValueError: 请求不存在或已过期 —— 由 API 层转 404，
                不静默当成「批准」。
        """
        request = self._pending.get(request_id)
        if request is None:
            raise ValueError(f"审批请求不存在或已处理：{request_id}")
        if self._expired(request):
            self._pending.pop(request_id, None)
            raise ValueError(f"审批请求已过期：{request_id}")

        try:
            parsed = (
                decision
                if isinstance(decision, ApprovalDecision)
                else ApprovalDecision(decision)
            )
        except ValueError as exc:
            raise ValueError(f"非法审批决策：{decision!r}") from exc

        result = ApprovalResult(
            request_id=request_id,
            plan_id=request.plan_id,
            step_id=request.step_id,
            decision=parsed,
            feedback=feedback,
            decided_at=datetime.now(),
        )
        self._history.append(result)
        self._pending.pop(request_id, None)
        logger.info(
            f"审批结论 {request_id} → {parsed.value}"
            f"（计划 {request.plan_id} 步骤 {request.step_id}）"
            + (f"，意见：{feedback}" if feedback else "")
        )
        return result


#: 全局单例 —— 编排器 / API 路由 / 结果验证器共用同一份状态，
#: 否则「API 报有 1 条待审批、编排器说没有」这种撕裂会立刻出现。
approval_gate = ApprovalGate()
