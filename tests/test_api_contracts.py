from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient

from src.api import session as kexi_session
from src.api.main import _DemoConnector, app
from tests.authkit import session_token

# 2026-10-24：D4 会话门控落地后，业务端点匿名一律 401。本文件的用例测的是
# **端点自身的行为**（协商链、聚合统计、页面渲染），不是门控本身 ——
# 门控由 test_api_guard.py 穷尽覆盖。因此这里带一个合法会话，而不是把它们
# 塞进公开白名单（那会让门控形同虚设）。
client = TestClient(app)
client.cookies.set(kexi_session.COOKIE_NAME, session_token())


# ═══════════════════════════════════════
# 1. 演示连接器签名对齐（B1 的根因锁）
# ═══════════════════════════════════════

@pytest.mark.parametrize("method", ["get_assignment_stats", "get_student_list"])
def test_demo_connector_accepts_teacher_scope_kwargs(method: str):
    """PlatformAgent 会下发 course_id/clazz_id/cpi，缺一个就 500。"""
    params = inspect.signature(getattr(_DemoConnector, method)).parameters
    for name in ("course_id", "clazz_id", "cpi"):
        assert name in params, (
            f"_DemoConnector.{method} 缺少参数 {name}；"
            "PlatformAgent._build_kwargs 会按方法名下发它，缺失将导致 "
            "NegotiationFailedError → demo-negotiation 500"
        )


@pytest.mark.asyncio
async def test_demo_connector_real_signature_call():
    """按真实调用形态传三个关键字，必须不抛异常。"""
    conn = _DemoConnector()
    stats = await conn.get_assignment_stats("CS101", clazz_id="12345", cpi="abc")
    assert stats["course_id"] == "CS101"
    assert stats["topic_scores"], "偏科演示需要非空的知识点得分"

    students = await conn.get_student_list("CS101", clazz_id="12345", cpi="abc")
    assert len(students) == 5


# ═══════════════════════════════════════
# 2. 协商演示端点（B1 的行为锁）
# ═══════════════════════════════════════

def test_demo_negotiation_returns_full_protocol_chain():
    """必须 200，且消息流含 REQUEST/OFFER/ACCEPT/RESULT 四类协商消息。"""
    resp = client.post("/api/agent-bus/demo-negotiation", json={"course_id": "CS101"})
    assert resp.status_code == 200, resp.text

    data = resp.json()
    assert data["course_id"] == "CS101"

    messages = data["history"]
    assert messages, "协商历史不应为空"
    types = {m["type"] for m in messages}
    for required in ("request", "offer", "accept", "result"):
        assert required in types, f"协商链缺少 {required} 消息（实际 {sorted(types)}）"

    # 偏科结论有内容可看（演示数据的薄弱/优势知识点都被识别出来）
    result = data["result"]
    assert result["weak"], "应识别出薄弱知识点"
    assert result["strong"], "应识别出优势知识点"
    assert "结论" in result["conclusion"] or "分析" in result["conclusion"]


def test_demo_negotiation_via_real_platform_agent_path():
    """沿真实调用链跑一遍：Analytics 经 Bus 向 Platform 取数 → 析偏科。

    这条断言覆盖的正是原先 500 的那一行（PlatformAgent → 连接器 kwargs）。
    """
    resp = client.post("/api/agent-bus/demo-negotiation", json={"course_id": "CS102"})
    assert resp.status_code == 200, resp.text
    topics = resp.json()["result"]["topics"]
    assert set(topics) == {"二叉树", "图", "动态规划", "排序", "哈希表"}


def test_agent_bus_history_shape():
    """前端消息流消费的字段契约。"""
    client.post("/api/agent-bus/demo-negotiation", json={"course_id": "CS101"})
    resp = client.get("/api/agent-bus/history")
    assert resp.status_code == 200

    body = resp.json()
    assert "capabilities" in body
    for m in body["messages"]:
        for field in ("type", "sender", "timestamp"):
            assert field in m, f"AgentMessage 缺少字段 {field}"


# ═══════════════════════════════════════
# 3. 聚合统计端点（控制台 KPI 数据源）
# ═══════════════════════════════════════

def test_system_stats_aggregates_all_sections():
    resp = client.get("/api/system/stats")
    assert resp.status_code == 200

    body = resp.json()
    assert body["errors"] == [], f"子系统取数失败：{body['errors']}"

    # 知识图谱来自 data/knowledge/knowledge_graph.yaml（48 节点 / 61 关系）
    # 2026-10-28：补回事故中丢失的 `dp → shortest_path` 边，60 → 61。
    # 与 test_knowledge_graph 的「声明唯一对数 == 图上边数」互为交叉校验。
    assert body["kg"]["nodes"] == 48
    assert body["kg"]["edges"] == 61

    assert body["rag"]["total_documents"] > 0, "教学语料块数量应大于 0"
    for field in ("total_knowledge_points", "mastery_rate", "today_reviews"):
        assert field in body["memory"]


# ═══════════════════════════════════════
# 4. 页面路由
# ═══════════════════════════════════════

@pytest.mark.parametrize(
    "path,marker",
    [
        ("/", "拾光"),
        ("/console", "执行看板"),
        ("/workspace", "工作台"),
    ],
)
def test_pages_served(path: str, marker: str):
    resp = client.get(path)
    assert resp.status_code == 200
    assert marker in resp.text, f"{path} 未渲染预期内容 {marker}"


def test_health():
    assert client.get("/health").json()["status"] == "ok"
"""
API 契约锁 —— Agent 协商演示端点 / 聚合统计端点 / 工作台路由

回归背景（会话总结 011 的 B1）：
`POST /api/agent-bus/demo-negotiation` 曾长期返回 500，堆栈为

    NegotiationFailedError: get_assignment_stats: 执行异常:
    _DemoConnector.get_assignment_stats() got an unexpected keyword argument 'clazz_id'

根因是 T6b 把教师视角读能力的签名扩成 ``course_id, clazz_id, cpi`` 之后，
api/main.py 里那个演示用 mock 连接器没有跟着改，而 PlatformAgent._build_kwargs
是按方法名统一下发这三个关键字的。于是前端的「演示协商」按钮、以及 T8 前端
e2e 的第 4 项检查全部失效，而 pytest 因为完全没有覆盖这个端点而全绿。

本文件的职责就是把这个缺口焊死：
  1. 演示连接器的签名必须与真实连接器对齐（多传/少传参数都直接红）
  2. demo-negotiation 必须 200 且产出完整的 REQUEST/OFFER/ACCEPT/RESULT 协商链
  3. /api/system/stats 必须聚合出 kg / rag / memory 三段且 errors 为空
  4. /console 与 /workspace 两个页面路由必须可达

全程不起浏览器、不联网（mock 连接器 + 本地图谱/向量库）。
"""

