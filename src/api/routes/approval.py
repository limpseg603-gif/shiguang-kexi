"""
审批闭环 API — 解决缺陷 D4：审批请求产生后无人可批、流程卡死

路由：
- GET  /api/approval/pending            待审批列表
- GET  /api/approval/history            审批历史（含 plan_id/step_id 留痕）
- POST /api/approval/{request_id}/decide  审批决策（同步恢复执行并返回最终报告）

设计决策（Session-005 确认）：
- decide 采用同步恢复：T7 前写操作为 placeholder，执行恢复耗时毫秒级
- 全局单例一致性：orchestrator / 本路由 / result_validator 共用
  全局 approval_gate，避免审批历史割裂
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from loguru import logger
from pydantic import BaseModel, Field

from src.config import settings
from src.harness.approval_gate import approval_gate
from src.llm.schemas import ApprovalDecision

router = APIRouter(prefix="/api/approval", tags=["approval"])


class DecideBody(BaseModel):
    """审批决策请求体"""

    decision: ApprovalDecision = Field(description="approved / rejected / modified")
    feedback: Optional[str] = Field(default=None, description="审批意见")


@router.get("/pending")
async def get_pending():
    """获取所有待审批请求（未过期的）。

    响应里**追加** ``expired_count`` / ``expired`` / ``hint``：
    ``requests`` 只含未过期项（形状不变，旧消费方不受影响），
    但过期项必须单独报出来 —— 否则它们就是静默消失（2026-11-03 实测：
    过期后本接口只回 ``{"count": 0, "requests": []}``，学生看不到任何解释，
    而那条执行其实永远停在待审批状态）。
    """
    pending = approval_gate.get_pending()
    expired = approval_gate.get_expired()
    hint = ""
    if expired:
        minutes = max(1, int(settings.approval_timeout // 60))
        hint = (
            f"有 {len(expired)} 条审批已过期（超过 {minutes} 分钟未处理）。"
            "过期后执行无法从断点续跑，把刚才的要求再说一次即可重新生成待办单。"
        )
    return {
        "count": len(pending),
        "requests": [req.model_dump(mode="json") for req in pending],
        "expired_count": len(expired),
        "expired": [req.model_dump(mode="json") for req in expired],
        "hint": hint,
    }


@router.get("/history")
async def get_history(limit: int = 20):
    """获取审批历史（含 plan_id/step_id 留痕，T1 回填）"""
    history = approval_gate.get_history(limit=limit)
    return {
        "count": len(history),
        "records": [rec.model_dump(mode="json") for rec in history],
    }


@router.post("/{request_id}/decide")
async def decide(request_id: str, body: DecideBody):
    """
    审批决策：批准/拒绝/修改

    - 批准(approved)/修改(modified)：同步恢复暂停的执行，返回最终报告
    - 拒绝(rejected)：触发 planner 重规划，跳过失敗步骤续跑
    - 若无对应暂停中的执行（已恢复/已过期）：返回决策结果并附 warning
    """
    # 延迟 import 避免应用启动时的重依赖链
    from src.harness.orchestrator import harness

    # ① 审批门控决策（request 不存在 → 404）
    try:
        result = approval_gate.decide(
            request_id=request_id,
            decision=body.decision,
            feedback=body.feedback,
        )
    except ValueError:
        raise HTTPException(
            status_code=404, detail=f"审批请求不存在或已处理: {request_id}"
        )

    response: dict = {
        "approval": result.model_dump(mode="json"),
    }

    # ② 同步恢复对应执行（plan_id 由 T1 回填至 ApprovalResult）
    plan_id = result.plan_id
    if plan_id and harness.get_paused(plan_id) is not None:
        report = await harness.resume(
            plan_id=plan_id,
            decision=result.decision,
            feedback=body.feedback,
        )
        response["report"] = report.model_dump(mode="json")
        logger.info(
            f"▶️ 审批后执行恢复完成: {plan_id} → {report.status}"
        )
    else:
        response["warning"] = (
            f"审批已记录，但计划 {plan_id or '(未知)'} 没有暂停中的执行"
            "（可能已恢复或过期）"
        )
        logger.warning(response["warning"])

    return response