"""
Harness 主编排器 — 串联全部组件，实现需求智能完整流程

执行流程：
理解意图 → 自主规划 → 展示计划 → 逐步执行（路由→审批→调度）→ 验证结果 → 汇报

审批闭环（T2）：
- 写操作（CHAOXING_WRITE）强制暂停等待人工审批，无视 auto_approve_readonly
- 暂停时完整保存执行现场（PausedExecution），decide 后从断点续跑
- 审批拒绝 → planner.replan 重规划（标记失败+清理下游依赖）→ 跳过续跑
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncIterator, Optional

from loguru import logger

from src.llm.schemas import (
    ApprovalDecision,
    ApprovalRequest,
    ExecutionPlan,
    ExecutionReport,
    PlanStep,
    SkillCategory,
    StepStatus,
    UserRole,
)
from src.harness.dataflow import DataFlowBus, StepContext
from src.harness.intent_parser import IntentParser
from src.harness.planner import Planner
from src.harness.model_router import ModelRouter
from src.harness.skill_registry import skill_registry as global_skill_registry
from src.harness.approval_gate import (
    ApprovalGate,
    approval_gate as global_approval_gate,
)
from src.harness.result_validator import ResultValidator
from src.harness.skill_registry import SkillRegistry


@dataclass
class PausedExecution:
    """因审批暂停的执行现场（decide 后据此恢复）"""

    plan: ExecutionPlan
    results: dict[int, Any]
    dataflow: DataFlowBus
    next_index: int
    auto_approve_readonly: bool
    request_id: str


class HarnessOrchestrator:
    """
    Harness 驾驭层主编排器

    使用方式:
        orchestrator = HarnessOrchestrator()
        result = await orchestrator.execute("帮我准备动态规划的课程")
        # 审批暂停后:
        result = await orchestrator.resume(plan_id, "approved")
    """

    def __init__(
        self,
        intent_parser: Optional[IntentParser] = None,
        planner: Optional[Planner] = None,
        model_router: Optional[ModelRouter] = None,
        approval_gate: Optional[ApprovalGate] = None,
        result_validator: Optional[ResultValidator] = None,
        skill_registry: Optional[SkillRegistry] = None,
    ):
        self.intent_parser = intent_parser or IntentParser()
        self.planner = planner or Planner()
        self.model_router = model_router or ModelRouter()
        # 生产路径默认绑定全局审批单例（API 路由/validator 共享状态）；
        # 测试可注入独立实例隔离
        self.approval_gate = approval_gate or global_approval_gate
        self.result_validator = result_validator or ResultValidator()
        # 默认绑定**全局注册表单例**，而不是新建实例。
        # 原因：Planner 的「未知 Skill」校验与 ApprovalGate 的 needs_approval 都以
        # 全局单例为「注册记录源」；若编排器另建一个空注册表，就会出现
        # 「计划校验认识这个技能、执行时却报未知 Skill」的双注册表漂移
        # （与「演示连接器签名漂移」同类问题）。测试可显式注入独立实例隔离。
        self.skill_registry = skill_registry or global_skill_registry

        # 步骤间数据流动总线（D2：上游输出注入下游 prompt）
        # 每次执行创建独立实例（暂停/恢复与并发执行互不污染）
        self.dataflow = DataFlowBus()

        # 执行上下文
        self._current_plan: Optional[ExecutionPlan] = None
        # 审批暂停注册表: plan_id → 执行现场
        self._paused: dict[str, PausedExecution] = {}

        # T5: AgentBus 引用（who_can 能力路由；由 attach_agent_bus 注入，默认 None 不影响现有执行）
        self._agent_bus: Optional[Any] = None

    # ═══════════════════════════════════════
    # 主执行入口
    # ═══════════════════════════════════════

    async def execute(
        self,
        user_input: str,
        user_role: UserRole = UserRole.STUDENT,
        auto_approve_readonly: bool = True,
    ) -> ExecutionReport:
        """
        执行一条完整的"需求智能"指令

        Args:
            user_input: 用户自然语言
            user_role: 用户角色
            auto_approve_readonly: 是否自动审批只读操作（写操作始终需人工审批）

        Returns:
            ExecutionReport 执行报告（审批暂停时 status=awaiting_approval）
        """
        logger.info(f"🚀 Harness 开始执行: 「{user_input[:80]}...」")

        # ① 意图理解
        intent = await self.intent_parser.parse(user_input, user_role)
        if intent.clarification_needed:
            logger.info(f"❓ 需要澄清: {intent.clarification_needed}")

        # ② 自主规划
        plan = await self.planner.create_plan(intent)
        self._current_plan = plan
        self.dataflow = DataFlowBus()
        self.dataflow.register_plan(plan)

        # ③ 按计划逐步执行（审批暂停时返回 awaiting_approval 报告）
        return await self._run_plan(plan, {}, 0, auto_approve_readonly)

    # ═══════════════════════════════════════
    # 执行循环（支持断点续跑）
    # ═══════════════════════════════════════

    async def _run_plan(
        self,
        plan: ExecutionPlan,
        results: dict[int, Any],
        start_index: int,
        auto_approve_readonly: bool,
    ) -> ExecutionReport:
        """
        从 start_index 起逐步执行计划，直至完成或审批暂停

        Args:
            plan: 执行计划
            results: 已完成步骤的结果表（续跑时传入既有结果）
            start_index: 起始步骤下标（resume 时指向断点）
            auto_approve_readonly: 只读操作自动审批开关
        """
        for index, step in enumerate(plan.steps):
            if index < start_index:
                continue

            # 审批检查：写操作强制暂停（T2 闭环核心）
            request = self._check_approval_pause(plan, step, auto_approve_readonly)
            if request is not None:
                self._paused[plan.plan_id] = PausedExecution(
                    plan=plan,
                    results=results,
                    dataflow=self.dataflow,
                    next_index=index,
                    auto_approve_readonly=auto_approve_readonly,
                    request_id=request.request_id,
                )
                logger.warning(
                    f"⏸️ 执行暂停: {plan.plan_id} 在步骤 {step.step_id} "
                    f"等待审批（{request.request_id}）"
                )
                return self._build_awaiting_report(plan, results, request)

            step_result = await self._execute_step(step)
            results[step.step_id] = step_result

        # ④ 结果验证
        report = await self.result_validator.validate(plan.intent, plan, results)
        logger.info(
            f"🏁 Harness 执行完成: {report.status} — "
            f"{report.steps_completed}/{report.steps_total} 步骤完成"
        )
        return report

    # ═══════════════════════════════════════
    # 审批恢复（decide 后的续跑入口）
    # ═══════════════════════════════════════

    async def resume(
        self,
        plan_id: str,
        decision: ApprovalDecision | str,
        feedback: Optional[str] = None,
    ) -> ExecutionReport:
        """
        恢复因审批暂停的执行

        Args:
            plan_id: 暂停中的计划 ID
            decision: 审批决策（approved / rejected / modified）
            feedback: 审批意见

        Returns:
            ExecutionReport 最终执行报告

        Raises:
            ValueError: 该计划没有暂停中的执行
        """
        paused = self._paused.pop(plan_id, None)
        if paused is None:
            raise ValueError(f"没有暂停中的执行: {plan_id}")

        decision = ApprovalDecision(decision)
        plan = paused.plan
        step = plan.steps[paused.next_index]

        # 恢复执行现场（DataFlow 总线原貌保留，上游输出可继续注入）
        self._current_plan = plan
        self.dataflow = paused.dataflow

        if decision == ApprovalDecision.REJECTED:
            reason = feedback or "未提供理由"
            logger.warning(f"🚫 审批拒绝: 步骤 {step.step_id} — {reason}")
            # 触发重规划（任务书 T2 验证3）：标记失败 + 清理下游依赖
            # 反馈统一带"审批拒绝"前缀，重规划日志与步骤错误均保留决策来源
            await self.planner.replan(plan, step, f"审批拒绝: {reason}")
            # 跳过被拒绝步骤，从下一步续跑
            return await self._run_plan(
                plan, paused.results, paused.next_index + 1,
                paused.auto_approve_readonly,
            )

        # APPROVED / MODIFIED：恢复执行当前步骤
        note = "（含修改意见）" if decision == ApprovalDecision.MODIFIED else ""
        logger.info(
            f"▶️ 审批通过{note}: 恢复执行 {plan.plan_id} 自步骤 {step.step_id}"
        )
        step.status = StepStatus.PENDING
        return await self._run_plan(
            plan, paused.results, paused.next_index,
            paused.auto_approve_readonly,
        )

    def get_paused(self, plan_id: str) -> Optional[PausedExecution]:
        """查询暂停中的执行现场（API 层用）"""
        return self._paused.get(plan_id)

    # ═══════════════════════════════════════
    # 流式执行（支持实时推送进度）
    # ═══════════════════════════════════════

    async def execute_stream(
        self,
        user_input: str,
        user_role: UserRole = UserRole.STUDENT,
    ) -> AsyncIterator[dict[str, Any]]:
        """
        流式执行 — 每完成一步就 yield 事件

        Yield 事件类型（对齐任务书 T3 六类 + step_failed）:
            {"type": "intent_parsed", "data": Intent}
            {"type": "plan_created", "data": ExecutionPlan}
            {"type": "step_started", "step_id": int, "description": str}
            {"type": "step_completed", "step_id": int, "result": Any}
            {"type": "step_failed", "step_id": int, "error": str}
            {"type": "approval_required", "data": ApprovalRequest}
            {"type": "execution_completed", "data": ExecutionReport}

        审批说明（T2）：遇到需审批步骤时 yield approval_required，
        保存执行现场后以 execution_completed(status=awaiting_approval) 结束流；
        客户端经 REST POST /api/approval/{id}/decide 恢复执行。
        流内等待升级属 T3 后续优化范畴。
        """
        # ① 意图理解
        intent = await self.intent_parser.parse(user_input, user_role)
        yield {"type": "intent_parsed", "data": intent.model_dump(mode="json")}

        # ② 自主规划
        plan = await self.planner.create_plan(intent)
        self._current_plan = plan
        self.dataflow = DataFlowBus()
        self.dataflow.register_plan(plan)
        yield {"type": "plan_created", "data": plan.model_dump(mode="json")}

        # ③ 逐步执行
        results: dict[int, Any] = {}
        for index, step in enumerate(plan.steps):
            # 审批检查（写操作强制暂停；只读自动放行）
            request = self._check_approval_pause(
                plan, step, auto_approve_readonly=True
            )
            if request is not None:
                self._paused[plan.plan_id] = PausedExecution(
                    plan=plan,
                    results=results,
                    dataflow=self.dataflow,
                    next_index=index,
                    auto_approve_readonly=True,
                    request_id=request.request_id,
                )
                yield {"type": "approval_required", "data": request.model_dump(mode="json")}
                awaiting = self._build_awaiting_report(plan, results, request)
                yield {"type": "execution_completed", "data": awaiting.model_dump(mode="json")}
                return

            yield {
                "type": "step_started",
                "step_id": step.step_id,
                "description": step.description,
            }

            try:
                result = await self._execute_step(step)
                results[step.step_id] = result
                yield {
                    "type": "step_completed",
                    "step_id": step.step_id,
                    "result": result,
                }
            except Exception as e:
                logger.error(f"步骤 {step.step_id} 失败: {e}")
                step.status = StepStatus.FAILED
                step.error = str(e)
                yield {
                    "type": "step_failed",
                    "step_id": step.step_id,
                    "error": str(e),
                }

        # ④ 结果验证
        report = await self.result_validator.validate(intent, plan, results)
        yield {"type": "execution_completed", "data": report.model_dump(mode="json")}

    # ═══════════════════════════════════════
    # 审批判定与暂停报告
    # ═══════════════════════════════════════

    def _check_approval_pause(
        self,
        plan: ExecutionPlan,
        step: PlanStep,
        auto_approve_readonly: bool,
    ) -> Optional[ApprovalRequest]:
        """
        判定步骤是否需要暂停等待审批；需要则创建审批请求并返回

        规则：
        - 写操作（CHAOXING_WRITE）强制人工审批，无视 auto_approve_readonly
        - 其他需审批操作仅在未开启只读自动审批时暂停
        - settings.auto_approve=True（开发模式）时 needs_approval 全 False
        - 已有通过/修改留痕的步骤不再重复暂停（resume 断点续跑的关键）
        """
        if not self.approval_gate.needs_approval(step):
            return None

        if self._is_step_approved(plan.plan_id, step):
            logger.info(
                f"  ✔️ 步骤 {step.step_id} 已有审批通过留痕，不再重复暂停"
            )
            return None

        # 「强制人工审批」的判定不能只看分类枚举：
        # 2026-09-14 学生端收口后，审批锚点从「超星写操作（CHAOXING_WRITE）」
        # 迁移到学生自己的写操作（把课程导入课表系统），它不属于 CHAOXING_WRITE
        # 分类。因此这里以「技能自带 requires_approval 标记」为准 —— 该标记的语义
        # 就是「必须人工确认」，与它写的是哪个系统无关。
        # 注意：仍不采纳步骤级 requires_approval —— 该标记表示「需要审批」，
        # 但只读类步骤在 auto_approve_readonly 下应自动放行（另有语义锁用例）。
        skill = global_skill_registry.get(step.skill_id)
        is_write = (
            step.skill_category == SkillCategory.CHAOXING_WRITE
            or (skill is not None and skill.requires_approval)
        )
        if not is_write and auto_approve_readonly:
            return None

        request = self.approval_gate.create_request(
            plan_id=plan.plan_id,
            step=step,
        )
        step.status = StepStatus.AWAITING_APPROVAL
        return request

    def _is_step_approved(self, plan_id: str, step: PlanStep) -> bool:
        """检查步骤是否已有 批准/修改 的审批留痕（基于 T1 回填的 plan_id/step_id）"""
        for record in self.approval_gate.get_history():
            if (
                record.plan_id == plan_id
                and record.step_id == step.step_id
                and record.decision
                in (ApprovalDecision.APPROVED, ApprovalDecision.MODIFIED)
            ):
                return True
        return False

    def _build_awaiting_report(
        self,
        plan: ExecutionPlan,
        results: dict[int, Any],
        request: ApprovalRequest,
    ) -> ExecutionReport:
        """构造审批暂停报告（status=awaiting_approval）"""
        steps_completed = sum(
            1 for s in plan.steps if s.status == StepStatus.COMPLETED
        )
        paused_step = next(
            (s for s in plan.steps if s.step_id == request.step_id), None
        )
        step_desc = paused_step.description if paused_step else f"步骤{request.step_id}"

        return ExecutionReport(
            plan_id=plan.plan_id,
            intent=plan.intent,
            status="awaiting_approval",
            steps_completed=steps_completed,
            steps_total=len(plan.steps),
            results=ResultValidator._summarize_results(results),
            summary=(
                f"执行已暂停：步骤「{step_desc}」需要你确认。"
                f"审批请求 {request.request_id} 已创建，"
                f"通过 POST /api/approval/{request.request_id}/decide 决策后执行将自动恢复"
            ),
            warnings=[
                f"待确认: {request.request_id}（步骤 {request.step_id}）"
            ],
            completed_at=datetime.now(),
        )

    # ═══════════════════════════════════════
    # 单个步骤执行
    # ═══════════════════════════════════════

    async def _execute_step(self, step: PlanStep) -> Any:
        """
        执行单个步骤

        流程：依赖检查 → 模型路由 → Skill调度 → 执行
        （审批判定由执行循环 _run_plan / execute_stream 统一处理）
        """
        # 检查依赖是否满足
        if step.depends_on:
            pending_deps = [
                d for d in step.depends_on
                if not self._is_step_done(d)
            ]
            if pending_deps:
                logger.warning(
                    f"步骤 {step.step_id} 依赖未满足: {pending_deps}，跳过"
                )
                step.status = StepStatus.SKIPPED
                return None

        # 模型路由
        model = self.model_router.route(step)
        logger.debug(
            f"  📍 Step {step.step_id}: {step.description} "
            f"→ {model.value if model else '无LLM'}"
        )

        # 执行
        step.status = StepStatus.RUNNING
        try:
            # DataFlow: 构建注入上游输出的执行上下文
            context = self.dataflow.build_context(
                step, self._current_plan.intent
            )
            result = await self._dispatch_skill(step, context)
            # 「技能没有执行体」不是「完成」。此前这里一律记 COMPLETED，
            # 结果报告写 success 1/1，而实际上什么都没做 —— 属于静默降级。
            if isinstance(result, dict) and result.get("status") == "not_implemented":
                step.status = StepStatus.FAILED
                step.error = str(
                    result.get("message")
                    or f"技能 {step.skill_id} 尚未实现"
                )
                step.result = result
                logger.error(
                    f"  ❌ Step {step.step_id}: 未实现 — {step.skill_id}"
                )
                return result
            # 执行体自己报的失败同样不是完成：handler 用 status=failed/error
            # 明确说了「这件事没做成」（如超星读失败、没有可导入的课程），
            # 若仍记 COMPLETED，报告会给出一个不成立的「目标已达成」。
            if isinstance(result, dict) and result.get("status") in ("failed", "error"):
                step.status = StepStatus.FAILED
                step.error = str(
                    result.get("reason")
                    or result.get("error")
                    or result.get("message")
                    or "执行体回报失败但未给出原因"
                )
                step.result = result
                logger.error(
                    f"  ❌ Step {step.step_id}: 执行体回报失败 — {step.error}"
                )
                return result
            step.status = StepStatus.COMPLETED
            step.result = result
            self.dataflow.record(step.step_id, result)
            logger.info(f"  ✅ Step {step.step_id}: 完成")
            return result
        except Exception as e:
            step.status = StepStatus.FAILED
            step.error = str(e)
            logger.error(f"  ❌ Step {step.step_id}: 失败 — {e}")
            # 触发重规划
            await self.planner.replan(
                self._current_plan, step, str(e)
            )
            return {"error": str(e)}

    async def _dispatch_skill(
        self, step: PlanStep, context: StepContext
    ) -> Any:
        """
        调度执行具体的 Skill —— 统一经 SkillRegistry.handler 通道

        所有技能（含 placeholder）的 handler 在 SkillRegistry 初始化时
        真实挂载，编排器不再持有任何硬编码 handler 映射。
        """
        skill = self.skill_registry.get(step.skill_id)
        if not skill:
            raise ValueError(f"未知 Skill: {step.skill_id}")

        if skill.handler is None:
            logger.warning(f"Skill 未注册 handler: {step.skill_id}")
            return {
                "status": "not_implemented",
                "skill_id": step.skill_id,
                "message": f"技能 {skill.name} 尚未注册执行体",
            }

        logger.debug(f"  🔧 调度 {step.skill_id} → {skill.name}")
        return await skill.handler(step, context)

    # ═══════════════════════════════════════
    # 辅助方法
    # ═══════════════════════════════════════

    def _is_step_done(self, step_id: int) -> bool:
        """检查步骤是否已完成"""
        if not self._current_plan:
            return True
        for step in self._current_plan.steps:
            if step.step_id == step_id:
                return step.status == StepStatus.COMPLETED
        return True

    def get_current_plan(self) -> Optional[ExecutionPlan]:
        """获取当前执行计划"""
        return self._current_plan

    # ═══════════════════════════════════════
    # AgentBus 接入（T5）
    # ═══════════════════════════════════════

    def attach_agent_bus(self, bus: Any) -> None:
        """接入 AgentBus，启用 who_can 能力路由（T5）"""
        self._agent_bus = bus
        logger.info("🔗 [Orchestrator] 已接入 AgentBus，who_can 路由可用")

    def who_can(self, capability: str) -> list[str]:
        """
        动态发现：哪些 Agent 可承接某能力（T5 验收1）

        委托 AgentBus.who_can；未接入 Bus 时返回空列表（不影响编排器现有执行路径）。
        """
        if self._agent_bus is None:
            return []
        return self._agent_bus.who_can(capability)


# 全局单例
harness = HarnessOrchestrator()
