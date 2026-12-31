"""
T3 验证测试 — WebSocket 实时进度（事件契约 + 审批衔接）

任务书 v4.0 T3 验证方法：
    Python websockets 客户端实测收到
    intent_parsed / plan_created / step_started / step_completed /
    approval_required / execution_completed 六类事件

本文件使用 TestClient.websocket_connect（ASGI 级真实 WS 通道，零 LLM、离线）；
真实 uvicorn + 真实 websockets 客户端的 E2E 见 scripts/e2e_t3_ws.py。
"""

from __future__ import annotations

import pytest

from src.llm.schemas import (
    ExecutionPlan,
    Intent,
    PlanStep,
    SkillCategory,
)


# ═══════════════════════════════════════
# 测试替身与工具
# ═══════════════════════════════════════

class _StubIntentParser:
    async def parse(self, user_input, user_role):
        return Intent(
            goal=f"处理「{user_input}」",
            action_type="lesson_prep",
            topic="动态规划",
            confidence=0.95,
        )


class _StubPlanner:
    def __init__(self, plan: ExecutionPlan):
        self._plan = plan

    async def create_plan(self, intent):
        return self._plan

    async def replan(self, plan, failed_step, feedback=""):
        return plan


def _plan_no_write() -> ExecutionPlan:
    """2 步计划（无写操作）：KG查询 → 生成习题"""
    intent = Intent(goal="出动态规划练习题", action_type="exercise_gen", topic="动态规划")
    steps = [
        PlanStep(
            step_id=1, action="query_prerequisites",
            description="查询「动态规划」的前置知识点",
            skill_id="kg.query_prerequisites", skill_category=SkillCategory.KG,
            depends_on=[], expected_output="前置知识点列表",
        ),
        PlanStep(
            step_id=2, action="gen_exercises",
            description="生成「动态规划」配套习题",
            skill_id="student.gen_practice", skill_category=SkillCategory.AGENT_STUDENT,
            depends_on=[1], expected_output="习题集",
        ),
    ]
    return ExecutionPlan(plan_id="plan_test_ws_ro", intent=intent, steps=steps)


def _plan_with_write() -> ExecutionPlan:
    """2 步计划（含写操作）：KG查询 → [写]导入课表

    写步骤用 `schedule.import_courses`：超星写技能已于 2026-09-14 下线。
    """
    intent = Intent(
        goal="把在学课程导入我的拾光课表", action_type="timetable_import",
        topic="动态规划", requires_external_action=True,
    )
    steps = [
        PlanStep(
            step_id=1, action="query_prerequisites",
            description="查询「动态规划」的前置知识点",
            skill_id="kg.query_prerequisites", skill_category=SkillCategory.KG,
            depends_on=[], expected_output="前置知识点列表",
        ),
        PlanStep(
            step_id=2, action="import_courses",
            description="把在学课程导入我的拾光课表",
            skill_id="schedule.import_courses", skill_category=SkillCategory.SCHEDULE,
            depends_on=[1], requires_approval=True, expected_output="导入确认",
        ),
    ]
    return ExecutionPlan(plan_id="plan_test_ws_rw", intent=intent, steps=steps)


def _mock_llm(monkeypatch):
    from src.llm import client as llm_module

    async def fake_chat(messages, **kwargs):
        return {"content": "NO"}

    async def fake_chat_json(messages, json_schema, **kwargs):
        return {"exercises": [], "summary": "mock"}

    monkeypatch.setattr(llm_module.llm_client, "chat", fake_chat)
    monkeypatch.setattr(llm_module.llm_client, "chat_json", fake_chat_json)


def _patch_harness(monkeypatch, plan: ExecutionPlan):
    """替换全局 harness 单例的意图解析器与规划器（测试后自动恢复）"""
    from src.harness.orchestrator import harness

    monkeypatch.setattr(harness, "intent_parser", _StubIntentParser())
    monkeypatch.setattr(harness, "planner", _StubPlanner(plan))


@pytest.fixture
def clean_global_state():
    """隔离全局 harness 暂停表与全局审批门控状态"""
    from src.harness.approval_gate import approval_gate as global_gate
    from src.harness.orchestrator import harness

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


def _collect_stream_events(client) -> list[dict]:
    """经 WS 发送一条指令，收集事件流直至 execution_completed"""
    events = []
    with client.websocket_connect("/ws/harness") as ws:
        ws.send_json({"input": "测试指令", "role": "teacher"})
        while True:
            evt = ws.receive_json()
            events.append(evt)
            if evt["type"] == "execution_completed":
                break
    return events


# ═══════════════════════════════════════
# 路径一：无写步骤 → 五类事件 + success 收尾
# ═══════════════════════════════════════

def test_ws_stream_event_contract_without_write(monkeypatch, clean_global_state):
    """T3 验证：WS 客户端收到事件契约且收尾为 success"""
    _mock_llm(monkeypatch)
    _patch_harness(monkeypatch, _plan_no_write())

    from fastapi.testclient import TestClient
    from src.api.main import app

    from tests.authkit import session_token

    client = TestClient(app)
    client.cookies.set("kexi_session", session_token())
    events = _collect_stream_events(client)
    types = [e["type"] for e in events]

    # 事件契约（无审批场景的五类）
    for required in (
        "intent_parsed", "plan_created", "step_started",
        "step_completed", "execution_completed",
    ):
        assert required in types, f"缺少事件: {required}"

    # 事件顺序：intent → plan → step → completed
    assert types.index("intent_parsed") < types.index("plan_created")
    assert types.index("plan_created") < types.index("step_started")

    # plan_created 携带步骤定义；execution_completed 收尾 success
    plan_evt = next(e for e in events if e["type"] == "plan_created")
    assert len(plan_evt["data"]["steps"]) == 2
    final = events[-1]["data"]
    assert final["status"] == "success"
    assert final["steps_completed"] == 2


# ═══════════════════════════════════════
# 路径二：含写步骤 → approval_required + awaiting 收尾 → REST decide 衔接
# ═══════════════════════════════════════

def test_ws_stream_approval_then_rest_decide(monkeypatch, clean_global_state, approval_probe):
    """T3 验证 + T2 衔接：WS 收到 approval_required（含请求数据），REST decide 恢复"""
    _mock_llm(monkeypatch)
    _patch_harness(monkeypatch, _plan_with_write())

    from fastapi.testclient import TestClient
    from src.api.main import app

    from tests.authkit import session_token

    client = TestClient(app)
    client.cookies.set("kexi_session", session_token())
    events = _collect_stream_events(client)
    types = [e["type"] for e in events]

    # 六类事件中的审批两类
    assert "approval_required" in types
    assert "execution_completed" in types

    approval_evt = next(e for e in events if e["type"] == "approval_required")
    assert approval_evt["data"]["step_id"] == 2
    assert approval_evt["data"]["request_id"].startswith("apr_")
    assert approval_evt["data"]["impact"]

    # 流以 awaiting_approval 收尾
    final = events[-1]["data"]
    assert final["status"] == "awaiting_approval"

    # REST decide 衔接：批准后同步恢复并完成（T2 锁定模式）
    request_id = approval_evt["data"]["request_id"]
    resp = client.post(
        f"/api/approval/{request_id}/decide", json={"decision": "approved"}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["approval"]["decision"] == "approved"
    assert data["report"]["status"] == "success"
    assert data["report"]["steps_completed"] == 2