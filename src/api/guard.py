"""会话门控 —— 把「谁能看、谁能动」集中成一张**显式清单**。

## 为什么需要它

平台此前只有两道保护：``/timetable`` 自己会检查会话、登录/登出端点自己处理。
其余端点（学生数据、课表桥接、课程关联、知识库检索、Agent 协商、控制台统计、
工作台追问、以及 WebSocket）**完全裸奔** —— 匿名请求一律 200。也就是说，
知道地址的人不登录就能读到学生的掌握度、课表、学习通课程关联，甚至调用
「一键建课」这类写操作（它只有 ``confirmed=true`` 一道表单校验，那不是身份）。

## 判定顺序

1. **``/api/`` 一律默认拒绝**，只有白名单里的（登录、登出、当前登录态、健康检查）
   放行。默认拒绝是刻意的：将来新增的端点若忘了申报，它会**自动受保护**，
   而不是自动裸奔 —— 后者才是这次缺陷的成因。
2. **页面按点名保护**（``/console``、``/workspace``）：未登录时**302 跳登录页**
   并带回跳目标，而不是甩一个 401 JSON 给浏览器（那是给调用方看的，不是给人看的）。
3. 其余路径（首页、登录页、静态资源、``/timetable``、``/docs``）放行 ——
   ``/timetable`` 自己那一段会做「未登录 → 跳登录页」的处理，不在这里重复。

## 与课表侧的分工

本模块只回答「智能体自己认不认这位学生」。真正打开课表系统时的免密跳转，
另由课表侧签发一次性票据（``agent_bridge/sso.py``）—— 两段各管一段。
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.api import session as kexi_session

#: 免登录的 API（精确匹配）。只放三类：探活、登录、登出/查登录态。
#: **不要**把业务读端点加进来 —— 「读」在这个系统里同样是隐私
#: （掌握度、课表、学习通关联都是学生的个人数据）。
PUBLIC_API_EXACT: frozenset[str] = frozenset({
    "/health",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
})

#: 免登录的 API 前缀（子路由整体放行，如 ``/api/auth/`` 将来加子路径）
PUBLIC_API_PREFIXES: tuple[str, ...] = ()

#: 需要登录的页面路径 → 未登录时 302 到登录页（带回跳目标）
#:
#: ``/timetable`` 必须在这里：内嵌之后课表带了笔记与聊天，属于学生个人数据；
#: 只在挂载层自己检查是不够的（子路径会绕过），所以按前缀整体纳入门控。
PROTECTED_PAGES: tuple[str, ...] = ("/console", "/workspace", "/timetable")

#: 课表子系统页面前缀（含 `/`，避免误伤 `/timetable` 精确路径）
TIMETABLE_SUBPATHS = "/timetable/"
#: 不走 Django 会话、因而不转发的子路径
TIMETABLE_PASSTHROUGH: tuple[str, ...] = (
    "/timetable/static/",
    "/timetable/media/",
    "/timetable/sso/",
)
#: Django 会话 cookie 名（settings.py 未改会话配置，用默认名）
DJANGO_SESSION_COOKIE = "sessionid"


def _is_public_api(path: str) -> bool:
    if path in PUBLIC_API_EXACT:
        return True
    return any(path.startswith(p) for p in PUBLIC_API_PREFIXES)


def _is_protected_page(path: str) -> bool:
    # 票据消费页**放行**：一次性签名票据本身就是凭据（TTL 60s、用后即焚），
    # 再由它建立 Django 会话。若这里也要求智能体会话，"登出后点课表"就没有
    # 可用路径 —— 而票据泄露面只有响应体那一瞬，没有额外风险。
    if path.startswith("/timetable/sso/"):
        return False
    # 精确匹配 + 斜杠子路径（``/console`` 与 ``/console/`` 都要挡住）
    return any(path == p or path.startswith(p + "/") for p in PROTECTED_PAGES)


def current_user(request: Request) -> str:
    """从请求 cookie 取出用户名；未登录返回空串（供端点内取「当前是谁」用）。"""
    payload = kexi_session.parse(request.cookies.get(kexi_session.COOKIE_NAME))
    return str(payload.get("u") or "") if payload else ""


class IdentityMismatch(RuntimeError):
    """请求声称的用户名与会话身份不符"""


def resolve_user(request: Request, claimed: str = "") -> str:
    """决定这次请求**代表谁**。

    规则：**会话身份优先**。请求体/查询串里的 ``username`` 只在与会话一致时
    才对得上下文，不一致就是 403 —— 不能默默用会话身份顶替（调用方以为自己在
    读 A，实际读到 B，比报错更难查），也不能默默听信参数（那等于门控没装）。

    会话不可用时才回落到 ``settings.timetable_username``：那只是为了兼容
    「还没接登录」的本地脚本；所有业务端点都在门控之后，正常路径走不到这里。
    """
    from src.config import settings

    session_user = current_user(request)
    claimed = (claimed or "").strip()
    if claimed and session_user and claimed != session_user:
        raise IdentityMismatch(
            f"请求声明的用户（{claimed}）与当前会话（{session_user}）不一致"
        )
    return claimed or session_user or (settings.timetable_username or "").strip()


def _unauthorized(path: str) -> JSONResponse:
    friendly = "请先登录后再使用（会话已过期或从未建立）。"
    return JSONResponse(
        status_code=401,
        content={
            "ok": False,
            "error": "unauthenticated",
            # ``detail`` 一并给出：前端各处的请求封装都是「取 detail 当错误文案」
            # （见 frontend/js/workspace.js 的 api()），缺了它界面上只会显示
            # 「HTTP 401」—— 一句学生看不懂、也做不了任何事的话。
            "detail": friendly,
            "friendly": friendly,
            "login": f"/login?next={quote(path)}",
        },
    )


class SessionGateMiddleware(BaseHTTPMiddleware):
    """HTTP 请求的会话门控。WebSocket 不走这里，需在各自的端点内自查。

    **静态资源必须放行** —— 登录页自己也要加载 CSS/JS；把静态资源挡住会让
    未登录用户看到一个裸 HTML，连登录框都点不动。
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # ① API：默认拒绝，白名单放行
        if path.startswith("/api/") and not _is_public_api(path):
            if not current_user(request):
                return _unauthorized(path)

        # ② 受保护页面：未登录跳登录页（带 next，登录后回到原处）
        elif _is_protected_page(path) and not current_user(request):
            return RedirectResponse(f"/login?next={quote(path)}", status_code=302)

        # ②' 课表子系统的 Django 页面：有智能体会话但还没有 Django 会话时，
        #     自动签一张一次性免密票据转过去（学生不该被要求登录两次）。
        #     * `/timetable` 精确路径是智能体自己的课表页，**不转发**；
        #     * 静态与媒体不走 Django 会话，转发会让 CSS 变成 302；
        #     * `/timetable/sso/` 本身是票据消费页，转发会自己套自己；
        #     * 只对 GET 转发 —— POST 被 302 会丢请求体。
        elif (
            request.method == "GET"
            and path.startswith(TIMETABLE_SUBPATHS)
            and not path.startswith(TIMETABLE_PASSTHROUGH)
            and current_user(request)
            and not request.cookies.get(DJANGO_SESSION_COOKIE)
        ):
            from src import timetable_embed

            if timetable_embed.is_ready():
                try:
                    return RedirectResponse(
                        timetable_embed.issue_sso_location(current_user(request), path),
                        status_code=302,
                    )
                except Exception:  # noqa: BLE001 — 票据签发失败就交给挂载层的降级页
                    logger.warning("课表免密票据签发失败，转交内嵌挂载处理")

        # ③ 身份注入请求上下文：端点内部（含按账户取凭据的连接器）靠它认人。
        #    必须以「无论成功失败都还原」的方式做 —— 否则上一个请求的身份会
        #    泄漏给复用同一事件循环的下一个请求（串号事故的经典成因）。
        from src.context import reset_current_account, set_current_account

        account = current_user(request)
        token = set_current_account(account) if account else None
        try:
            return await call_next(request)
        finally:
            if token is not None:
                reset_current_account(token)