"""
D8 复现测试 — result_validator 处理 rejected 审批历史时崩溃

缺陷背景（任务书 v4.0 D8）：
    approval_gate.get_history() 返回 list[ApprovalResult]，
    原 ApprovalResult 模型仅 request_id/decision/feedback/decided_at 四字段，
    result_validator.validate() 中 `h.step_id` 在审批历史含 rejected 记录时
    触发 AttributeError（短路求值使其成为潜伏 bug）。

本测试在修复前应失败（AttributeError），修复后应通过。
"""

from __future__ import annotations

import pytest

from src.harness import result_validator
from src.harness.approval_gate import approval_gate
from src.harness.result_validator import ResultValidator
from src.llm.schemas import (
    ApprovalDecision,
    ExecutionPlan,
    Intent,
    PlanStep,
    SkillCategory,
    StepStatus,
)


@pytest.fixture
def clean_approval_gate():
    """隔离全局审批门控状态，测试结束后恢复"""
    saved_pending = dict(approval_gate._pending)
    saved_history = list(approval_gate._history)
    approval_gate._pending.clear()
    approval_gate._history.clear()
    try:
        yield approval_gate
    finally:
        approval_gate._pending.clear()
        approval_gate._history.clear()
        approval_gate._pending.update(saved_pending)
        approval_gate._history.extend(saved_history)


def _make_plan() -> tuple[Intent, ExecutionPlan]:
    # 2026-09-14：审批锚点由「上传教案到超星」（教师写）改为学生侧写操作。
    # 本用例只校验 ResultValidator 对审批历史为 rejected 时的容错，
    # 与具体技能实现无关，故用中性 skill_id 即可。
    intent = Intent(
        goal="把我的在学课程导入拾光课表",
        action_type="other",
        topic="dp",
        requires_external_action=True,
    )
    step = PlanStep(
        step_id=1,
        action="import_courses",
        description="把我的在学课程导入拾光课表",
        skill_id="schedule.import_courses",
        skill_category=SkillCategory.AGENT_STUDENT,
        depends_on=[],
        requires_approval=True,
        expected_output="导入确认",
    )
    plan = ExecutionPlan(plan_id="plan_test_d8", intent=intent, steps=[step])
    return intent, plan


async def test_validate_with_rejected_approval_in_history(
    clean_approval_gate, monkeypatch
):
    """D8 复现：审批历史含 rejected 记录时 validate() 不得抛 AttributeError"""
    intent, plan = _make_plan()
    step = plan.steps[0]

    # 构造一条 rejected 审批历史（触发 h.step_id 求值路径）
    gate = clean_approval_gate
    request = gate.create_request(plan_id=plan.plan_id, step=step)
    gate.decide(
        request.request_id, ApprovalDecision.REJECTED, feedback="内容未达标"
    )

    # 步骤已执行完成，进入结果验证环节
    step.status = StepStatus.COMPLETED
    results = {1: {"status": "ok"}}

    # 避免真实 LLM 调用（目标达成评估）
    async def fake_chat(*args, **kwargs):
        return {"content": "NO"}

    monkeypatch.setattr(result_validator.llm_client, "chat", fake_chat)

    validator = ResultValidator()
    # 修复前：AttributeError: 'ApprovalResult' object has no attribute 'step_id'
    report = await validator.validate(intent, plan, results)

    # 修复后的正确行为：识别出 1 条被拒绝的审批并写入警告
    assert any("审批拒绝" in w for w in report.warnings)
    assert report.steps_completed == 1
    assert report.steps_total == 1


async def test_rejected_approval_from_other_plan_does_not_contaminate(
    clean_approval_gate, monkeypatch
):
    """**别的计划**被拒的审批，不得算到本次计划的账上（2026-10-08 修）。

    背景：审批历史是**进程级**的（`approval_gate._history` 跨请求累积），
    而原先的过滤只比对 `step_id`、**不看 `plan_id`** —— 于是「上一个请求里
    被拒的第 1 步」会让本次完全无关的计划也报「有 1 个步骤被审批拒绝」，
    状态被压成 `partial`。实测复现：复习计划三步全部跑完、无任何审批动作，
    报告却带着这条警告。
    """
    intent, plan = _make_plan()
    step = plan.steps[0]
    gate = clean_approval_gate

    # 一条**属于另一个计划**的拒绝记录（step_id 与本次计划的步骤相同）
    other = gate.create_request(plan_id="plan_someone_else", step=step)
    gate.decide(other.request_id, ApprovalDecision.REJECTED, feedback="与我无关")

    step.status = StepStatus.COMPLETED
    results = {1: {"status": "ok"}}

    async def fake_chat(*args, **kwargs):
        return {"content": "YES"}

    monkeypatch.setattr(result_validator.llm_client, "chat", fake_chat)

    report = await ResultValidator().validate(intent, plan, results)
    assert not any("审批拒绝" in w for w in report.warnings), (
        f"别的计划的拒绝记录污染了本次报告：{report.warnings}"
    )
    assert report.status == "success"


async def test_goal_eval_unavailable_is_not_reported_as_achieved(
    clean_approval_gate, monkeypatch
):
    """评估器不可用时**不得**给出「✅ 已达成」（2026-10-14 P5 修）。

    背景：原兜底是 ``return len(warnings) <= 1`` —— 只要警告不超过 1 条就判"达成"。
    实测后果很具体：2 步只完成 1 步、带 1 条警告的报告，界面上写着
    「✅ 目标已达成」。这是把推断当事实输出，本项目的口径不允许。

    本用例刻意造出**恰好 1 条警告**（一条属于本计划的审批拒绝），
    这正是旧代码会误判成"达成"的那个区间。
    """
    intent, plan = _make_plan()
    step = plan.steps[0]
    gate = clean_approval_gate
    request = gate.create_request(plan_id=plan.plan_id, step=step)
    gate.decide(request.request_id, ApprovalDecision.REJECTED, feedback="内容未达标")

    step.status = StepStatus.COMPLETED
    results = {1: {"status": "ok"}}

    async def boom(*args, **kwargs):
        raise RuntimeError("LLM 不可用（未配置 Key 或网络不可达）")

    monkeypatch.setattr(result_validator.llm_client, "chat", boom)

    report = await ResultValidator().validate(intent, plan, results)

    assert "✅" not in report.summary, f"评估缺席却报了达成：{report.summary}"
    # 2026-11-03：摘要里的 ✅ 已按「全站零 emoji」去掉，所以上面那条断言会
    # 恒真。补两条真正能判红的 —— 断言的是**结论措辞**，不是那个符号。
    assert "目标已达成" not in report.summary, f"评估缺席却报了达成：{report.summary}"
    assert report.goal_achieved is not True, "三态里「判定不了」不得写成 True"
    assert "未经验证" in report.summary
    assert any("未经评估" in w for w in report.warnings), report.warnings
