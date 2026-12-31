"""结果验证 —— 把「跑完了」和「目标达成了」分开。

## 核心口径：三态，不是二态

目标是否达成有三态：**达成 / 未达成 / 未经验证**。
把第三态强行归到前两者，是本项目历史上最严重的一类错误：

* 旧实现 ``return len(warnings) <= 1`` —— 只要警告不超过一条就判「达成」。
  实测后果很具体：3 步只完成 2 步、带 1 条警告的报告，界面上写着
  「✅ 目标已达成」。这是把推断当事实输出。
* 现在：评估器（大模型）不可用时，``goal_achieved=None``，摘要里写
  「未经验证」，警告里写「未经评估」。界面据此显示中性状态，不显示对勾。

## 审批拒绝只算本计划的账

审批历史是**进程级**的，跨请求累积。早期实现只比对 ``step_id``、不看
``plan_id``，于是「上一个请求里被拒的第 1 步」会让本次完全无关的计划
也被写成"有步骤被拒绝"，状态被压成 ``partial``。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from loguru import logger

from src.llm.client import llm_client
from src.llm.schemas import (
    ApprovalDecision,
    ExecutionPlan,
    ExecutionReport,
    Intent,
    ModelProvider,
    StepStatus,
)

__all__ = ["ResultValidator"]

#: 摘要长度上限：报告要能塞进界面卡片，不能把整个结果贴上去
_SUMMARY_LIMIT = 600


class ResultValidator:
    """执行结果验证器。"""

    async def validate(
        self,
        intent: Optional[Intent],
        plan: ExecutionPlan,
        results: dict[Any, Any],
    ) -> ExecutionReport:
        """汇总执行结果并给出报告。

        Args:
            intent: 本次执行的意图（可为空，缺省取 ``plan.intent``）
            plan: 执行计划（步骤状态是主要事实来源）
            results: ``step_id → 结果``
        """
        intent = intent or plan.intent
        steps = list(plan.steps)
        total = len(steps)
        completed = sum(1 for s in steps if s.status == StepStatus.COMPLETED)
        failed = [s for s in steps if s.status == StepStatus.FAILED]
        skipped = [s for s in steps if s.status == StepStatus.SKIPPED]
        awaiting = [s for s in steps if s.status == StepStatus.AWAITING_APPROVAL]

        warnings: list[str] = []

        # ① 审批拒绝：只认本计划的留痕
        rejected = self._rejected_steps(plan.plan_id)
        if rejected:
            warnings.append(
                f"审批拒绝：计划 {plan.plan_id} 的步骤 {sorted(rejected)} 已被人工拒绝，"
                "相关目标未执行"
            )

        # ② 失败/跳过
        for step in failed:
            warnings.append(
                f"步骤 {step.step_id}「{step.description or step.action}」失败："
                f"{step.error or '未提供原因'}"
            )
        for step in skipped:
            warnings.append(
                f"步骤 {step.step_id}「{step.description or step.action}」被跳过"
                "（前置失败）"
            )

        # ③ 缺结果（状态说完成但没结果 —— 属于实现问题，必须报出来）
        for step in steps:
            if step.status == StepStatus.COMPLETED and step.step_id not in results:
                warnings.append(
                    f"步骤 {step.step_id} 标记完成但没有结果数据（疑似执行体未返回）"
                )

        # ④' 澄清请求：步骤做完了，但"做"的是提问 —— 报告不能说「目标已达成」
        clarified = [
            s for s in steps
            if isinstance(s.result, dict)
            and s.result.get("status") == "needs_clarification"
        ]

        if awaiting:
            status = "awaiting_approval"
        elif clarified:
            status = "needs_clarification"
            warnings.append(
                "需要补充信息才能继续："
                + "；".join(
                    str(s.result.get("question") or s.description or "")
                    for s in clarified
                )[:200]
            )
        elif total == 0:
            status = "failed"
            warnings.append("计划为空，没有任何可执行步骤")
        elif completed == total:
            status = "success"
        elif completed > 0:
            status = "partial"
        else:
            status = "failed"

        # ⑤ 目标达成评估（三态）
        goal_text = (intent.goal if intent and intent.goal else "") or "(未提供目标)"
        if clarified:
            # 还没动手就评估"目标是否达成"没有意义，也不该花一次模型调用
            achieved, eval_note = None, "尚未开始执行（等待补充信息）"
            summary = (
                f"需要你补充信息：{clarified[0].result.get('question') or ''}"
            ).strip()
        else:
            achieved, eval_note = await self._evaluate_goal(intent, plan, results, status)
            if achieved is None:
                warnings.append(
                    f"未经评估：目标达成情况无判定依据（{eval_note}）"
                )
                summary = (
                    f"目标达成情况未经验证——{eval_note}。"
                    f"已执行 {completed}/{total} 步，目标：{goal_text}"
                )
            elif achieved:
                # 不带 ✅：这行字直接显示在控制台「执行报告」区，而全站零 emoji
                #（e2e_ui_consistency 的白名单只放 ○ ● ✓ ✕ 这类排版符号）。
                # 2026-11-03 实测界面：报告区出现「✅ 目标已达成」。
                summary = f"目标已达成：{goal_text}（{completed}/{total} 步完成）"
            else:
                summary = f"目标未达成：{goal_text}（{completed}/{total} 步完成）"
                warnings.append("评估器判定目标未达成，建议查看失败步骤或补充信息")

        if len(summary) > _SUMMARY_LIMIT:
            summary = summary[: _SUMMARY_LIMIT - 1] + "…"

        report = ExecutionReport(
            plan_id=plan.plan_id,
            intent=intent,
            status=status,
            steps_completed=completed,
            steps_total=total,
            results=self._summarize_results(results),
            summary=summary,
            warnings=warnings,
            goal_achieved=achieved,
            completed_at=datetime.now(),
        )
        logger.info(
            f"结果验证 {plan.plan_id}: status={status} "
            f"{completed}/{total} 达成评估={achieved}"
        )
        return report

    # ── 内部 ──

    @staticmethod
    def _rejected_steps(plan_id: str) -> set[int]:
        """本计划里被拒绝的步骤号（按 plan_id 过滤，避免跨请求污染）。"""
        try:
            from src.harness.approval_gate import approval_gate
        except Exception:  # noqa: BLE001
            return set()
        out: set[int] = set()
        for record in approval_gate.get_history():
            if getattr(record, "plan_id", "") != plan_id:
                continue
            if record.decision in (
                ApprovalDecision.REJECTED,
                ApprovalDecision.REJECTED.value,
            ):
                step_id = getattr(record, "step_id", None)
                if step_id is not None:
                    out.add(int(step_id))
        return out

    @staticmethod
    def _summarize_results(results: dict[Any, Any]) -> dict[str, Any]:
        """把结果压成可 JSON 化的摘要（超长内容截断，保留形状）。"""
        out: dict[str, Any] = {}
        for key, value in (results or {}).items():
            out[str(key)] = ResultValidator._shrink(value)
        return out

    @staticmethod
    def _shrink(value: Any, depth: int = 0) -> Any:
        if depth > 3:
            return "…"
        if isinstance(value, dict):
            return {str(k): ResultValidator._shrink(v, depth + 1) for k, v in list(value.items())[:20]}
        if isinstance(value, (list, tuple)):
            return [ResultValidator._shrink(v, depth + 1) for v in list(value)[:20]]
        if isinstance(value, str):
            return value if len(value) <= 500 else value[:500] + "…"
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return str(value)[:200]

    async def _evaluate_goal(
        self,
        intent: Optional[Intent],
        plan: ExecutionPlan,
        results: dict[Any, Any],
        status: str,
    ) -> tuple[Optional[bool], str]:
        """让大模型判断「目标是否达成」。

        返回 ``(True/False/None, 说明)``。**None 表示判定不了**，
        绝不在异常时给出乐观答案。
        """
        if status == "awaiting_approval":
            return None, "执行在审批处暂停，尚无最终结果"

        goal = (intent.goal if intent else "") or plan.intent.goal if plan.intent else ""
        if not goal:
            return None, "未提供可判定的目标"

        completed_desc = "\n".join(
            f"- 步骤{s.step_id} {s.description or s.action}: "
            f"{'完成' if s.status == StepStatus.COMPLETED else str(s.status)}"
            for s in plan.steps
        )[:1200]

        # 只给「完成/未完成」评估器没法判断目标是否达成 —— 它需要看到**做了什么**。
        # 之前这里没带结果，模型只好回 UNKNOWN，于是每次执行都是「未经验证」。
        # 摘要走 _shrink（每段 500 字、最多 20 项），不会把 prompt 撑爆。
        results_desc = json.dumps(
            self._summarize_results(results), ensure_ascii=False
        )[:2000]

        messages = [
            {
                "role": "system",
                "content": (
                    "你是教学系统的结果评估器。判断「执行结果是否达成了用户目标」。"
                    "只回答一个词：YES（已达成）或 NO（未达成）。"
                    "信息不足以下结论时回答 UNKNOWN。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"用户目标：{goal}\n\n执行情况：\n{completed_desc}\n\n"
                    f"各步骤产出（截断）：\n{results_desc}\n\n"
                    "是否达成？只答 YES / NO / UNKNOWN。"
                ),
            },
        ]
        try:
            resp = await llm_client.chat(
                messages,
                provider=ModelProvider.DEEPSEEK,
                temperature=0.0,
                # 答一个词只需几个 token，但**思考型模型把预算先花在推理上**：
                # 给 8 会被推理吃光、content 返回空串。64 足够推完并落一个词；
                # 客户端另有「空答 + reasoning 打满」的自动抬预算兜底。
                max_tokens=64,
            )
        except Exception as exc:  # noqa: BLE001 - 评估缺席必须如实报告
            logger.warning(f"目标达成评估失败（将标记为未经验证）：{exc}")
            return None, f"评估器不可用：{type(exc).__name__}"

        content = ""
        if isinstance(resp, dict):
            content = str(resp.get("content") or "")
        elif isinstance(resp, str):
            content = resp
        word = content.strip().upper()

        if word.startswith("YES") or word.startswith("是"):
            return True, ""
        if word.startswith("NO") or word.startswith("否"):
            return False, ""
        logger.warning(f"评估器返回无法判读的内容：{content[:60]!r}")
        return None, f"评估器返回不可判读（{content[:30]!r}）"
