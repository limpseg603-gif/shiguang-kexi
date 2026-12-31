"""
D4 验证测试 — 审批闭环（暂停 → 决策 → 恢复/重规划）

任务书 v4.0 T2 验证标准：
1. 发起写操作 → 执行暂停且 pending 列表可见
2. decide(approve) → 执行恢复并完成
3. decide(reject) → 触发 planner 重规划事件
4. pytest 覆盖三条路径（本文件 6 项，含 API 层与语义锁）

全程 mock LLM（零成本、离线可重复）；KG 使用真实本地图谱。
"""

from __future__ import annotations

import pytest

from src.harness.approval_gate import ApprovalGate
from src.harness.orchestrator import HarnessOrchestrator, PausedExecution
from src.llm.schemas import (
    ApprovalDecision,
    ExecutionPlan,
    Intent,
    PlanStep,
    SkillCategory,
    StepStatus,
)


# ═══════════════════════════════════════
# 测试替身与工具
# ═══════════════════════════════════════

class _StubIntentParser:
    async def parse(self, user_input, user_role):
        return Intent(
            goal=f"处理「{user_input}」",
            action_type="platform_operation",
            topic="动态规划",
            requires_external_action=True,
            confidence=0.95,
        )


class _StubPlanner:
    """返回固定计划；replan 记录调用并复用真实重规划逻辑"""

    def __init__(self, plan: ExecutionPlan):
        self._plan = plan
        self.replan_calls: list[tuple[int, str]] = []

    async def create_plan(self, intent):
        return self._plan

    async def replan(self, plan, failed_step, feedback=""):
        self.replan_calls.append((failed_step.step_id, feedback))
        failed_step.status = StepStatus.FAILED
        failed_step.error = feedback
        for step in plan.steps:
            if failed_step.step_id in step.depends_on:
                step.depends_on.remove(failed_step.step_id)
        return plan


def _approval_plan() -> ExecutionPlan:
    """3 步计划：KG查询 → [写]导入课表 → 生成习题（依赖写步骤）

    写步骤锚定 `schedule.import_courses`：2026-09-14 学生端收口后，
    超星写技能（cx.upload_content 等）已整体下线，审批锚点迁移到学生自己的
    唯一真实写操作（见 tests/conftest.py 的说明）。
    """
    intent = Intent(
        goal="把在学课程导入我的拾光课表",
        action_type="platform_operation",
        topic="动态规划",
        requires_external_action=True,
    )
    steps = [
        PlanStep(
            step_id=1,
            action="query_prerequisites",
            description="查询「动态规划」的前置知识点",
            skill_id="kg.query_prerequisites",
            skill_category=SkillCategory.KG,
            depends_on=[],
            expected_output="前置知识点列表",
        ),
        PlanStep(
            step_id=2,
            action="import_courses",
            description="把在学课程导入我的拾光课表",
            skill_id="schedule.import_courses",
            skill_category=SkillCategory.SCHEDULE,
            depends_on=[1],
            requires_approval=True,
            expected_output="上传确认",
        ),
        PlanStep(
            step_id=3,
            action="gen_exercises",
            description="生成「动态规划」配套习题",
            skill_id="student.gen_practice",
            skill_category=SkillCategory.AGENT_STUDENT,
            depends_on=[2],
            expected_output="习题集",
        ),
    ]
    return ExecutionPlan(plan_id="plan_test_approval", intent=intent, steps=steps)


def _mock_llm(monkeypatch):
    """拦截全部 LLM 调用（验证器评估 + 习题生成）"""
    from src.llm import client as llm_module

    async def fake_chat(messages, **kwargs):
        return {"content": "NO"}

    async def fake_chat_json(messages, json_schema, **kwargs):
        return {"exercises": [], "summary": "mock"}

    monkeypatch.setattr(llm_module.llm_client, "chat", fake_chat)
    monkeypatch.setattr(llm_module.llm_client, "chat_json", fake_chat_json)


def _make_orchestrator(plan: ExecutionPlan, gate: ApprovalGate) -> tuple:
    planner = _StubPlanner(plan)
    orchestrator = HarnessOrchestrator(
        intent_parser=_StubIntentParser(),
        planner=planner,
        approval_gate=gate,
    )
    return orchestrator, planner


@pytest.fixture
def clean_global_state():
    """隔离全局 harness 暂停表与全局审批门控状态"""
    from src.harness.orchestrator import harness
    from src.harness.approval_gate import approval_gate as global_gate

    saved_paused = dict(harness._paused)
    saved_pending = dict(global_gate._pending)
    saved_history = list(global_gate._history)
    harness._paused.clear()
    global_gate._pending.clear()
    global_gate._history.clear()
    try:
        yield
    finally:
        harness._paused.clear()
        harness._paused.update(saved_paused)
        global_gate._pending.clear()
        global_gate._pending.update(saved_pending)
        global_gate._history.clear()
        global_gate._history.extend(saved_history)


# ═══════════════════════════════════════
# 路径一：写操作 → 执行暂停 + pending 可见
# ═══════════════════════════════════════

async def test_write_step_pauses_and_pending_visible(monkeypatch):
    """T2 验证1：写操作暂停执行，pending 列表可见，后续步骤未执行"""
    _mock_llm(monkeypatch)
    gate = ApprovalGate()
    orchestrator, _ = _make_orchestrator(_approval_plan(), gate)

    # auto_approve_readonly 默认 True —— 写操作仍须强制暂停（语义锁）
    report = await orchestrator.execute("把动态规划教案上传到超星")

    assert report.status == "awaiting_approval"
    assert "审批" in report.summary

    plan = orchestrator.get_current_plan()
    s1, s2, s3 = plan.steps
    assert s1.status == StepStatus.COMPLETED
    assert s2.status == StepStatus.AWAITING_APPROVAL
    assert s3.status == StepStatus.PENDING, "暂停后的后续步骤不得执行"

    pending = gate.get_pending()
    assert len(pending) == 1
    assert pending[0].step_id == 2
    assert pending[0].plan_id == plan.plan_id

    # DataFlow 现场保留：step1 的 KG 输出已入总线
    assert orchestrator.dataflow.get(1) is not None


# ═══════════════════════════════════════
# 路径二：decide(approve) → 恢复并完成
# ═══════════════════════════════════════

async def test_approve_resumes_execution_to_success(monkeypatch, approval_probe):
    """T2 验证2：批准后执行从断点恢复，全部步骤完成"""
    _mock_llm(monkeypatch)
    gate = ApprovalGate()
    orchestrator, _ = _make_orchestrator(_approval_plan(), gate)

    await orchestrator.execute("把在学课程导入我的拾光课表")
    plan = orchestrator.get_current_plan()
    request = gate.get_pending()[0]
    gate.decide(request.request_id, ApprovalDecision.APPROVED)

    report = await orchestrator.resume(plan.plan_id, "approved")

    assert report.status == "success"
    assert report.steps_completed == 3
    s1, s2, s3 = plan.steps
    assert all(s.status == StepStatus.COMPLETED for s in plan.steps)
    # 写步骤真实经过了 SkillRegistry.handler 通道（handler 由 approval_probe 替换为替身，
    # 因为真实 import_courses 会去写课表 —— 那需要课表子系统在跑）
    assert s2.result["status"] == "placeholder"
    assert s2.result["skill"] == "schedule.import_courses"
    # 暂停现场已消费
    assert orchestrator.get_paused(plan.plan_id) is None


# ═══════════════════════════════════════
# 路径三：decide(reject) → 触发重规划
# ═══════════════════════════════════════

async def test_reject_triggers_replan_and_continues(monkeypatch):
    """T2 验证3：拒绝触发 planner.replan，失败步骤被跳过，下游依赖清理后续跑"""
    _mock_llm(monkeypatch)
    gate = ApprovalGate()
    orchestrator, planner = _make_orchestrator(_approval_plan(), gate)

    await orchestrator.execute("把在学课程导入我的拾光课表")
    plan = orchestrator.get_current_plan()
    request = gate.get_pending()[0]
    gate.decide(request.request_id, ApprovalDecision.REJECTED, feedback="导入范围不对")

    report = await orchestrator.resume(plan.plan_id, "rejected", feedback="导入范围不对")

    # 重规划事件被触发（任务书核心断言）
    assert planner.replan_calls, "审批拒绝必须触发 planner.replan"
    assert planner.replan_calls[0][0] == 2

    s1, s2, s3 = plan.steps
    assert s2.status == StepStatus.FAILED
    assert "审批拒绝" in (s2.error or "")
    # 下游依赖被重规划清理，步骤 3 得以续跑
    assert 2 not in s3.depends_on
    assert s3.status == StepStatus.COMPLETED
    assert report.steps_completed == 2
    assert report.status == "partial"


# ═══════════════════════════════════════
# 语义对照：非写类审批步骤在只读自动审批下放行
# ═══════════════════════════════════════

async def test_readonly_approval_step_auto_passes(monkeypatch):
    """auto_approve_readonly=True 时，非写类的需审批步骤自动放行（不产生暂停）"""
    _mock_llm(monkeypatch)
    intent = Intent(goal="查询动态规划前置知识", action_type="review", topic="动态规划")
    step = PlanStep(
        step_id=1,
        action="query_prerequisites",
        description="查询「动态规划」的前置知识点",
        skill_id="kg.query_prerequisites",
        skill_category=SkillCategory.KG,
        depends_on=[],
        requires_approval=True,  # 步骤级标记需审批，但非写操作
        expected_output="前置知识点列表",
    )
    plan = ExecutionPlan(plan_id="plan_test_readonly", intent=intent, steps=[step])
    gate = ApprovalGate()
    orchestrator, _ = _make_orchestrator(plan, gate)

    report = await orchestrator.execute("查询动态规划前置知识")

    assert report.status == "success"
    assert plan.steps[0].status == StepStatus.COMPLETED
    assert gate.get_pending() == []


# ═══════════════════════════════════════
# API 层：pending → decide(approve) → 同步恢复完成
# ═══════════════════════════════════════

def test_api_pending_then_decide_completes(monkeypatch, clean_global_state, approval_probe):
    """T2 验证1+2 的 HTTP 形态：GET pending 可见，POST decide 同步恢复

    用 ``approval_probe`` 把写技能换成替身：本用例守的是**审批 HTTP 闭环**，
    不是「课表导入」这件事本身。真实 handler 需要上游课程数据与课表子系统，
    不加替身就会把「没有可导入的课程」当成审批链路的失败（2026-10-26 修：
    编排器不再把执行体的 failed 记成完成，这条依赖才暴露出来）。
    """
    _mock_llm(monkeypatch)
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.harness.approval_gate import approval_gate as global_gate
    from src.harness.dataflow import DataFlowBus
    from src.harness.orchestrator import harness

    # 预置全局暂停现场（绕过意图解析的 LLM 调用）
    plan = _approval_plan()
    plan.steps[0].status = StepStatus.COMPLETED
    plan.steps[1].status = StepStatus.AWAITING_APPROVAL
    request = global_gate.create_request(plan_id=plan.plan_id, step=plan.steps[1])

    bus = DataFlowBus()
    bus.register_plan(plan)
    kg_output = [{"id": "recursion", "name": "递归与分治", "difficulty": 3}]
    bus.record(1, kg_output)
    harness._paused[plan.plan_id] = PausedExecution(
        plan=plan,
        results={1: kg_output},
        dataflow=bus,
        next_index=1,
        auto_approve_readonly=True,
        request_id=request.request_id,
    )

    from tests.authkit import session_token

    client = TestClient(app)
    client.cookies.set("kexi_session", session_token())

    # ① pending 列表可见
    resp = client.get("/api/approval/pending")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert body["requests"][0]["request_id"] == request.request_id
    assert body["requests"][0]["step_id"] == 2

    # ② decide(approve) → 同步恢复并完成
    resp = client.post(
        f"/api/approval/{request.request_id}/decide",
        json={"decision": "approved"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["approval"]["decision"] == "approved"
    # T1 回填的留痕字段经 API 透出
    assert data["approval"]["step_id"] == 2
    assert data["approval"]["plan_id"] == plan.plan_id
    assert data["report"]["status"] == "success"
    assert all(s.status == StepStatus.COMPLETED for s in plan.steps)

    # ③ 历史留痕可查
    resp = client.get("/api/approval/history")
    assert resp.status_code == 200
    history = resp.json()["records"]
    assert any(r["request_id"] == request.request_id for r in history)


def test_api_decide_unknown_request_returns_404(clean_global_state):
    """decide 未知/已处理的请求 → 404，不 500"""
    from fastapi.testclient import TestClient

    from src.api.main import app

    from tests.authkit import session_token

    client = TestClient(app)
    client.cookies.set("kexi_session", session_token())
    resp = client.post(
        "/api/approval/apr_nonexistent/decide", json={"decision": "approved"}
    )
    assert resp.status_code == 404


# ═══════════════════════════════════════
# 路径四：decide(modified) —— 放行但留意见，不是拒绝
# ═══════════════════════════════════════

async def test_modified_decision_resumes_and_keeps_feedback(monkeypatch, approval_probe):
    """``modified`` = 「同意，但按我的意见改」：与 approved 同样放行，意见入留痕。

    这条路径此前**没有任何用例**（2026-11-03 补）。语义上它最容易被实现成
    「含糊通过」：既不拒绝、也不记录意见 —— 那样学生提的修改要求就消失了。
    """
    _mock_llm(monkeypatch)
    gate = ApprovalGate()
    orchestrator, planner = _make_orchestrator(_approval_plan(), gate)

    await orchestrator.execute("把在学课程导入我的拾光课表")
    plan = orchestrator.get_current_plan()
    request = gate.get_pending()[0]
    result = gate.decide(
        request.request_id, ApprovalDecision.MODIFIED, feedback="只导入必修课"
    )

    # ① 留痕：决策值为 modified，且意见被保存
    assert result.decision == ApprovalDecision.MODIFIED
    assert result.feedback == "只导入必修课"
    assert result.plan_id == plan.plan_id
    assert result.step_id == 2

    # ② 放行：与 approved 一样续跑到底，不触发重规划
    report = await orchestrator.resume(plan.plan_id, "modified", feedback="只导入必修课")
    assert report.status == "success"
    assert report.steps_completed == 3
    assert all(s.status == StepStatus.COMPLETED for s in plan.steps)
    assert planner.replan_calls == [], "modified 不是拒绝，不该触发重规划"

    # ③ 历史里能查到这条 modified（不然「谁要求改的」无从追溯）
    hist = gate.get_history()
    assert hist and hist[-1].decision == ApprovalDecision.MODIFIED
    assert hist[-1].feedback == "只导入必修课"


# ═══════════════════════════════════════
# 路径五：过期待办单 —— 不假装成功
# ═══════════════════════════════════════

def test_expired_request_hidden_from_pending_and_not_decidable(clean_global_state):
    """过期的待办单：pending 里看不到，decide 明确报「已过期」，不留乐观结论。

    过期语义的理由写在 ``approval_gate`` 模块 docstring：学生半夜看到的卡片，
    第二天早上才点「同意」时执行现场早已不在 —— 批准了也续跑不了，
    与其假装成功，不如说已过期（本项目「禁止静默降级」的直接应用）。
    """
    from datetime import datetime, timedelta

    from src.harness.approval_gate import approval_gate as global_gate

    plan = _approval_plan()
    request = global_gate.create_request(plan_id=plan.plan_id, step=plan.steps[1])

    # 未过期时可见
    assert [r.request_id for r in global_gate.get_pending()] == [request.request_id]

    # 拨到过去（等价于 settings.approval_timeout 已耗尽）
    request.expires_at = datetime.now() - timedelta(seconds=1)

    assert global_gate.get_pending() == [], "过期请求不得出现在待审批列表"
    # 但必须能被单独查到 —— 直接丢掉就等于「静默消失」
    assert [r.request_id for r in global_gate.get_expired()] == [request.request_id]

    with pytest.raises(ValueError) as exc:
        global_gate.decide(request.request_id, "approved")
    assert "过期" in str(exc.value), f"报错要说清是过期，实际：{exc.value}"

    # 过期请求被丢弃，且**不写入历史** —— 不能留下一条「已批准」的假留痕
    assert global_gate.get_request(request.request_id) is None
    assert all(r.request_id != request.request_id for r in global_gate.get_history())

    # 再次 decide → 仍是 404 语义（请求已不存在）
    with pytest.raises(ValueError):
        global_gate.decide(request.request_id, "approved")


def test_api_pending_reports_expired_separately(clean_global_state):
    """``GET /api/approval/pending`` 必须把过期项**单独报出来**，而不是静默丢弃。

    2026-11-03 实测：过期后该接口只回 ``{"count": 0, "requests": []}`` ——
    学生看到「没有待审批」，而那条执行永远停在待审批状态，没有任何解释。
    这与 ``approval_gate`` 模块承诺的「明确告知已过期」相反。

    契约：``count`` / ``requests`` 只含未过期项（形状不变，旧消费方不受影响），
    另追加 ``expired_count`` / ``expired`` / ``hint``。
    """
    from datetime import datetime, timedelta

    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.config import settings
    from src.harness.approval_gate import approval_gate as global_gate
    from src.llm.schemas import PlanStep, SkillCategory

    from tests.authkit import session_token

    plan = _approval_plan()
    fresh = global_gate.create_request(plan_id=plan.plan_id, step=plan.steps[1])
    stale = global_gate.create_request(plan_id="plan_stale", step=plan.steps[1])
    stale.expires_at = datetime.now() - timedelta(seconds=1)

    client = TestClient(app)
    client.cookies.set("kexi_session", session_token())
    body = client.get("/api/approval/pending").json()

    assert body["count"] == 1
    assert [r["request_id"] for r in body["requests"]] == [fresh.request_id]
    assert body["expired_count"] == 1
    assert [r["request_id"] for r in body["expired"]] == [stale.request_id]
    # 过期项不带「可批」的错觉：hint 要说清为什么、以及下一步怎么办
    assert "已过期" in body["hint"]
    assert str(max(1, settings.approval_timeout // 60)) in body["hint"]
    assert "再说一次" in body["hint"]

    # 无过期项时计数为 0、hint 为空 —— 别在正常状态下也挂一句警告
    global_gate._pending.pop(stale.request_id, None)
    body2 = client.get("/api/approval/pending").json()
    assert body2["expired_count"] == 0 and body2["expired"] == []
    assert body2["hint"] == ""


def test_execute_returns_pending_approval_payload(monkeypatch, clean_global_state):
    """``POST /api/harness/execute`` 暂停时必须把**待办单本身**一并回传。

    2026-11-03 实测：这里原来只回 ``ExecutionReport``（键里没有 ``approval``），
    而控制台的 HTTP 回落分支写的是
    ``if (body.status === 'awaiting_approval' && body.approval)`` —— 条件恒假，
    审批卡在 HTTP 路径下从不出现。审批请求 id 只出现在 summary 的散文里，
    机器读不到，等于让人自己去翻日志。
    """
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.harness.approval_gate import approval_gate as global_gate
    from src.harness.dataflow import DataFlowBus
    from src.harness.orchestrator import harness
    from src.llm.schemas import ExecutionReport

    from tests.authkit import session_token

    plan = _approval_plan()
    plan.steps[0].status = StepStatus.COMPLETED
    plan.steps[1].status = StepStatus.AWAITING_APPROVAL
    request = global_gate.create_request(plan_id=plan.plan_id, step=plan.steps[1])
    harness._paused[plan.plan_id] = PausedExecution(
        plan=plan,
        results={1: []},
        dataflow=DataFlowBus(),
        next_index=1,
        auto_approve_readonly=True,
        request_id=request.request_id,
    )

    async def fake_execute(text, **kwargs):
        return ExecutionReport(
            plan_id=plan.plan_id,
            status="awaiting_approval",
            steps_completed=1,
            steps_total=3,
            summary="执行已暂停，等待审批",
        )

    monkeypatch.setattr(harness, "execute", fake_execute)

    client = TestClient(app)
    client.cookies.set("kexi_session", session_token())
    resp = client.post(
        "/api/harness/execute", json={"input": "把在学课程导入课表", "role": "student"}
    )
    assert resp.status_code == 200
    body = resp.json()

    assert body["status"] == "awaiting_approval"
    ap = body.get("approval")
    assert ap, "暂停时没回传审批请求 —— 前端拿不到可点的卡片"
    assert ap["request_id"] == request.request_id
    assert ap["skill_id"] == "schedule.import_courses"
    # impact 是人话：审批卡要能说清「这一步会改动什么」
    assert ap["impact"] and len(ap["impact"]) >= 12
    # 原有报告键不因追加而丢失（形状兼容）
    assert body["plan_id"] == plan.plan_id and "summary" in body