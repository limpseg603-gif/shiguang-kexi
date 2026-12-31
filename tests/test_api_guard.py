"""D4 回归锁 —— 会话门控（2026-10-08）。

## 缺陷背景

平台此前只有 ``/timetable`` 与登录/登出端点自己做会话检查，**其余全部业务端点
匿名可访问且返回 200** —— 学生的掌握度、课表栅格、学习通课程关联、知识库检索、
Agent 协商、控制台聚合统计、工作台追问，以及 WebSocket，全都不设防。
写操作（如 ``/api/courses/create`` 一键建课）也只有前端表单的 ``confirmed``
一道校验，那不是身份校验。

## 本文件钉死三件事

1. **默认拒绝是穷尽的** —— 不是抽查几个端点，而是遍历 ``app.routes`` 里的
   **每一条** ``/api/`` 路由逐个发匿名请求，除白名单外一律必须 401。
   将来谁加了新端点又忘了申报，只要它**没在白名单里**，这里就继续绿 ——
   因为默认拒绝；而若有人图方便把它塞进白名单，下面那条白名单断言会红。
2. **白名单是极小的、被点名的** —— 数量与内容都写死在断言里。放行一个端点
   必须是一次显式修改（并会在 code review 里被看见），不能顺手加。
3. **页面走 302、WebSocket 走 4401** —— 浏览器要的是「跳登录页」，脚本要的是
   「连不上」，两种客户端不能共用同一种拒绝方式。
"""

from __future__ import annotations

import pytest

from src.api.guard import (
    PROTECTED_PAGES,
    PUBLIC_API_EXACT,
    SessionGateMiddleware,
    resolve_user,
)
from src.api.main import app
from tests.authkit import TEST_USER, authed_client, session_token

#: 会出现「有路径参数」的端点，上面的遍历覆盖不到，单独点名
PARAM_API_PATHS = ["/api/approval/{request_id}/decide"]

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _api_routes() -> list[tuple[str, str]]:
    """遍历出所有**无路径参数**的 /api/ 路由（方法, 路径）。"""
    out: list[tuple[str, str]] = []
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None)
        if not path.startswith("/api/") or not methods:
            continue
        if "{" in path:
            continue
        for m in sorted(methods):
            if m in _MUTATING or m == "GET":
                out.append((m, path))
    return sorted(set(out))


API_ROUTES = _api_routes()


# ═══════════════════════════════════════
# 0. 门控确实装着
# ═══════════════════════════════════════

def test_gate_middleware_installed():
    """中间件被摘掉的话，下面所有断言都会「碰巧」通过（因为没人拦），
    所以先单独钉住它的存在。

    顺带钉住顺序：CORS 必须在门控**外层**，否则未登录的 401 缺 CORS 头，
    浏览器端只会看到语焉不详的跨域错误而不是「请先登录」。
    """
    stack = [m.cls for m in app.user_middleware]
    assert SessionGateMiddleware in stack, "会话门控中间件未安装"
    from starlette.middleware.cors import CORSMiddleware

    assert stack.index(CORSMiddleware) < stack.index(SessionGateMiddleware), (
        f"CORS 应在门控外层（当前栈自外向内为 {stack}）"
    )


# ═══════════════════════════════════════
# 1. 穷尽遍历：业务 API 一律 401
# ═══════════════════════════════════════

@pytest.mark.parametrize("method,path", API_ROUTES)
def test_business_api_rejects_anonymous(anon_client, method: str, path: str):
    if path in PUBLIC_API_EXACT:
        pytest.skip(f"{path} 在公开白名单里")
    resp = anon_client.request(
        method, path, json={} if method in _MUTATING else None
    )
    assert resp.status_code == 401, (
        f"{method} {path} 匿名访问返回了 {resp.status_code}，应当是 401 —— "
        "业务端点默认拒绝，任何例外都必须进 PUBLIC_API_EXACT 并在本文件注明理由"
    )
    body = resp.json()
    assert body["error"] == "unauthenticated"
    assert body["login"].startswith("/login?next=")


@pytest.mark.parametrize("path", PARAM_API_PATHS)
def test_business_api_with_path_params_rejects_anonymous(anon_client, path: str):
    real = path.replace("{request_id}", "apr_probe")
    resp = anon_client.post(real, json={"decision": "approved"})
    assert resp.status_code == 401, f"POST {real} 匿名返回 {resp.status_code}"


def test_route_coverage_is_not_trivially_small():
    """防止「路由没被遍历到」造成的假绿。

    本平台 API 面很宽（学生/分析/RAG/图谱/协商/系统/课表/课程/审批…），
    若哪天这里只剩个位数，说明遍历逻辑坏了，而不是端点变少了。
    """
    assert len(API_ROUTES) >= 30, f"只遍历到 {len(API_ROUTES)} 条 API 路由，遍历逻辑可能失效"


# ═══════════════════════════════════════
# 2. 白名单必须是极小的、被点名的
# ═══════════════════════════════════════

def test_public_allowlist_is_minimal_and_named():
    """放行一个端点 = 一次显式修改。这个断言就是那道「必须过目」的坎。

    当前白名单只有四类，每一类的理由：
      /health           —— 探活，部署与监控要用，不含任何用户数据
      /api/auth/login   —— 不登录就登不了录
      /api/auth/logout  —— 清理自己的会话
      /api/auth/me      —— 导航栏据此显示「登录 / 昵称」，匿名时必须可答
    """
    assert PUBLIC_API_EXACT == {
        "/health",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/me",
    }, (
        "公开白名单发生了变化。请确认新条目**确实不含用户数据**且**确实必须匿名可用**，"
        "然后同步更新本断言与 src/api/guard.py 的说明。"
    )


# ═══════════════════════════════════════
# 3. 公开端点仍然可用
# ═══════════════════════════════════════

@pytest.mark.parametrize("path", ["/health", "/api/auth/me"])
def test_public_endpoints_stay_open(anon_client, path: str):
    resp = anon_client.get(path)
    assert resp.status_code == 200
    if path == "/api/auth/me":
        assert resp.json()["logged_in"] is False


# ═══════════════════════════════════════
# 4. 页面 → 302 带 next；WebSocket → 4401
# ═══════════════════════════════════════

@pytest.mark.parametrize("path", PROTECTED_PAGES)
def test_protected_pages_redirect_to_login(anon_client, path: str):
    resp = anon_client.get(path, follow_redirects=False)
    assert resp.status_code == 302, f"{path} 未登录返回 {resp.status_code}"
    loc = resp.headers.get("location", "")
    assert loc.startswith("/login?next=")
    assert path in loc, "回跳目标必须带上，否则登录后回不到原页面"


def test_static_assets_stay_public(anon_client):
    """登录页自己也要加载 CSS/JS —— 挡住静态资源会让未登录用户看到裸 HTML。"""
    resp = anon_client.get("/static/css/lumiclay.css", follow_redirects=False)
    assert resp.status_code == 200


def test_ws_harness_rejects_anonymous(anon_client):
    """HTTP 中间件不经过 WS 握手，这一步必须由端点自查。"""
    from starlette.websockets import WebSocketDisconnect

    with anon_client.websocket_connect("/ws/harness") as ws:
        with pytest.raises(WebSocketDisconnect) as ei:
            ws.receive_json()
        assert ei.value.code == 4401


def test_ws_harness_accepts_session(auth_client):
    """已登录时 WS 正常握手（不被 4401 关掉）。

    这里只验「握手能建立」—— 事件流契约由 test_ws_harness.py 负责，
    避免同一个契约在两处各断言一份、日后互相漂移。
    """
    with auth_client.websocket_connect("/ws/harness") as ws:
        assert ws is not None


# ═══════════════════════════════════════
# 5. 已登录可用 + 身份不可冒充
# ═══════════════════════════════════════

def test_authenticated_api_works(auth_client):
    resp = auth_client.get("/api/system/stats")
    assert resp.status_code == 200
    assert resp.json()["errors"] == []


def test_identity_cannot_be_impersonated(auth_client):
    """登录的 A 传 `username=B` —— 必须 403，不能读到 B 的数据。

    这是门控「有没有意义」的分水岭：只挡匿名、不挡冒充的话，会话就只是个
    装饰品。**不静默顶替**也是刻意的：调用方以为在读 B、实际读到 A，比报错更难查。
    """
    resp = auth_client.post(
        "/api/courses/links",
        json={"username": "somebody_else", "confirmed": True, "links": []},
    )
    assert resp.status_code == 403
    assert "身份不一致" in str(resp.json().get("detail", ""))


def test_resolve_user_prefers_session_over_env_default():
    """会话身份优先于 .env 的 TIMETABLE_USERNAME 默认值。"""
    from src.api import session as kexi_session
    from src.config import settings

    class _Req:
        def __init__(self, token):
            self.cookies = {kexi_session.COOKIE_NAME: token}

    who = resolve_user(_Req(session_token()))
    assert who == TEST_USER
    # 会话缺失时才回落到配置默认值（本地脚本场景）
    assert resolve_user(_Req(None)) == (settings.timetable_username or "").strip()
