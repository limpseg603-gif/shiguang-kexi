"""测试用的会话工具（2026-10-08 D4）。

门控落地后，业务端点需要合法会话。这里把「怎么造一个」集中一处，避免每个
测试文件各写一遍 —— 也避免有人图省事去改服务端加测试后门。

**这不是后门**：签名用的密钥与服务器同源（``SESSION_SECRET``，未配置时由
``AGENT_BRIDGE_TOKEN`` 派生）。能拿到这个密钥的人本来就能以任意身份操作该系统；
这里只是把「已经握在手里的密钥」用起来。

登录**流程**本身（表单 → Django authenticate → 建会话）由
``scripts/e2e_sso_flow.py`` 用真实浏览器覆盖，不在这里替代。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

#: 测试身份 —— 与 .env 的 TIMETABLE_USERNAME 对齐，避免身份不一致 403
TEST_USER = "sdyh"


def session_token() -> str:
    """签一个合法会话 cookie 值。"""
    from src.api import session as kexi_session

    return kexi_session.issue(TEST_USER, "测试学生", "student")


def authed_client() -> TestClient:
    """带合法会话的 TestClient（不入 lifespan，够端点级用例用）。"""
    from src.api import session as kexi_session
    from src.api.main import app

    client = TestClient(app)
    client.cookies.set(kexi_session.COOKIE_NAME, session_token())
    return client


def anon_client() -> TestClient:
    """不带会话的 TestClient —— 专门用来验门控。"""
    from src.api.main import app

    return TestClient(app)
