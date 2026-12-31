"""API 主入口 —— 智能体对外唯一的 HTTP 面（48 个端点：43 API + 5 页面）。

## 分层

* **门控**（:mod:`src.api.guard`）在最外层之下、CORS 之内：默认拒绝、
  白名单极小、页面 302、WebSocket 4401。
* **业务**全部委托给既有模块：``harness``（编排）、``kg_query``（图谱）、
  ``study_planner``/``recommender``/``risk_forecast``（个性化）、
  ``timetable_embed``（课表内嵌，进程内桥接）、``course_links``/``align``
  （课程对齐）、``auth.store``（账户）。
  本文件**不做算法**，只做「取参数 → 调模块 → 转 JSON」。

## 三条硬规矩

1. **不静默降级**：子系统不可用时返回明确错误（含原因与修复建议），
   绝不返回空数据冒充"没有数据"。唯一的例外是 :func:`_section` 的
   ``errors`` 收集 —— 那是控制台 KPI 的刻意设计：某一段挂了不影响其它段，
   但挂掉的原因会出现在 ``errors`` 里，界面照常显示。
2. **请求体容错解析**：openapi 里请求体是 ``additionalProperties: true``，
   字段名没有 schema 可依。因此 :func:`_need` 缺字段时返回 400 并**点名**
   缺哪个，而不是抛 500。
3. **生成类端点先过额度**（:func:`_guard_quota`）：确定性计算与读取不计额度 ——
   "查图谱也扣次数"会让学生在最需要的时候被拦住。
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware

from src.api import session as kexi_session
from src.api.guard import SessionGateMiddleware, current_user, resolve_user
from src.api.routes.approval import router as approval_router
from src.config import settings
from src.llm.quota import QuotaExceeded, quota

# ═══════════════════════════════════════
# 应用与中间件
# ═══════════════════════════════════════

app = FastAPI(
    title="拾光 · 课隙 —— 学生端教学智能体",
    version="1.0.0",
    docs_url="/docs",
)

# 注意顺序：**先门控、后 CORS**。后加的中间件在最外层，
# 因此未登录的 401 也会带上 CORS 头 —— 否则浏览器只报跨域错误，
# 看不出"请先登录"。
app.add_middleware(SessionGateMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(approval_router)


@app.exception_handler(QuotaExceeded)
async def _quota_exceeded_handler(request: Request, exc: QuotaExceeded) -> JSONResponse:
    """额度耗尽 → 429。``friendly`` 是给界面直接显示的文案。"""
    decision = exc.decision
    return JSONResponse(
        {
            "error": "quota_exceeded",
            "scope": decision.scope,
            "detail": decision.detail,
            "friendly": decision.detail,
        },
        status_code=429,
        headers={"Retry-After": str(max(1, decision.retry_after or 60))},
    )


# ═══════════════════════════════════════
# 路径与静态资源
# ═══════════════════════════════════════

FRONTEND = Path(settings.project_root) / "frontend"


def _page(name: str) -> HTMLResponse:
    """读取页面文件。缺失时返回可读说明页，而不是 500（故障要说人话）。"""
    path = FRONTEND / name
    if not path.exists():
        return HTMLResponse(
            f"<h1>页面缺失</h1><p>{name} 不在 frontend/ 下，恢复未完成。</p>",
            status_code=500,
        )
    return HTMLResponse(path.read_text(encoding="utf-8", errors="replace"))


if FRONTEND.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND)), name="static")


# ═══════════════════════════════════════
# 出错页：浏览器导航给页面，接口调用给 JSON
# ═══════════════════════════════════════
# 默认行为是无论谁访问都回 {"detail":"Not Found"} —— 用户在地址栏敲错一个
# 字母，屏幕上就是一坨 JSON。这里只对「浏览器导航」换成可读页面；
# /api/ 与 /timetable/ 的响应形状一个字都不动（课表侧有自己的 Django 404 页）。

_ERR_COPY: dict[int, tuple[str, str]] = {
    403: ("没有权限", "这个页面需要另一个身份才能打开。刚切换过账号的话，重新登录一次即可。"),
    404: ("页面不存在", "地址在拾光里找不到。可能是敲错了一个字母，也可能这个页面还没做出来。"),
    405: ("请求方式不对", "这个地址不接受当前的请求方式。"),
    500: ("服务出错了", "服务端在处理这一步时抛了异常。刷新一次通常能恢复；仍然失败请记下时间点。"),
    # 502/503 不是内部错误码，是这套系统**最常出现**的两个失败：
    # 502 来自 _bridge_error（课表桥接挂了），503 来自学习通不可用 / 账户库不可用。
    # 不写进这张表的话，浏览器导航命中它们会拿到裸 JSON，比 500 还难看。
    502: ("课表服务没有响应", "课表子系统这一侧没有正常应答。稍等几秒再试；如果一直这样，说明桥接进程没起来。"),
    503: ("服务暂时不可用", "这一步依赖的外部服务暂时连不上（学习通或账户库）。稍后重试，或先绑定学习通账号。"),
}


def _wants_html(request: Request) -> bool:
    """只有浏览器导航才换成页面；接口和课表子站保持原样。"""
    path = request.url.path
    if path.startswith("/api/") or path.startswith("/timetable"):
        return False
    return "text/html" in request.headers.get("accept", "")


def _error_page(status: int) -> str:
    title, lede = _ERR_COPY.get(status, ("出错了", "这个请求没能完成。"))
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{status} {title} &mdash; 拾光 · 课隙</title>
<link rel="stylesheet" href="/static/css/fonts.css" />
<link rel="stylesheet" href="/static/css/lumiclay.css?v=9.0" />
<link rel="stylesheet" href="/static/css/console.css?v=20261104c" />
<!-- 导航右侧的登录态由 session.js 填充；不引它，错误页就永远显示空槽位，
     和其余四页又不一样了 -->
<script defer src="/static/js/session.js"></script>
</head>
<body class="page-body">

<!-- 导航外壳必须与四页**逐项一致**（2026-11-04）。这里此前少了「接口文档」、
     也少了 .top-nav-actions 包裹 —— 在 404 页上就变成「从别处点过来导航项
     当场少一个」，正是「导航栏没有做继承」的一部分。 -->
<nav class="top-nav">
  <a href="/" class="nav-brand">
    <svg viewBox="0 0 24 24" fill="none"><circle cx="6" cy="18" r="2.8" fill="#211C3A"/><circle cx="12" cy="8" r="3" fill="none" stroke="#211C3A" stroke-width="1.8"/><circle cx="18" cy="16" r="2.4" fill="#211C3A"/><line x1="8.4" y1="16.6" x2="10" y2="10.2" stroke="rgba(33,28,58,.5)" stroke-width="1"/><line x1="14" y1="10.2" x2="16" y2="14.8" stroke="rgba(33,28,58,.5)" stroke-width="1"/></svg>
    拾光 · 课隙
  </a>
  <div class="top-nav-links">
    <a href="/timetable">我的课表</a>
    <a href="/console">控制台</a>
    <a href="/workspace">工具台</a>
    <a href="/docs">接口文档</a>
  </div>
  <div class="top-nav-actions">
    <span class="nav-session" data-nav-session></span>
  </div>
</nav>

<main class="page-main page-main--narrow">
  <section class="page-intro">
    <div class="eyebrow">error {status}</div>
    <h1>{title}</h1>
    <p>{lede}</p>
    <div class="row-actions">
      <a class="btn-primary" href="/">回到首页</a>
      <a class="btn-ghost" href="/timetable">打开我的课表</a>
      <a class="btn-ghost" href="/login">重新登录</a>
    </div>
  </section>
</main>

<footer class="foot">
  <div class="container">
    <span>拾光 · 课隙 &mdash; 学业求解智能体</span>
    <span class="foot-note">[ 把时间，还给自己 ]</span>
  </div>
</footer>

</body>
</html>
"""


@app.exception_handler(StarletteHTTPException)
async def _http_error_page(request: Request, exc: StarletteHTTPException):
    """浏览器导航遇到 4xx/5xx 时给人看的页面；其余情况沿用默认 JSON。"""
    if exc.status_code in _ERR_COPY and _wants_html(request):
        return HTMLResponse(_error_page(exc.status_code), status_code=exc.status_code)
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


# ═══════════════════════════════════════
# 请求体解析（容错 + 点名缺字段）
# ═══════════════════════════════════════

class _BadRequest(Exception):
    """请求体缺字段 / 类型不对。"""


async def _body(request: Request) -> dict[str, Any]:
    try:
        raw = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _need(body: dict[str, Any], key: str, *, alias: Iterable[str] = ()) -> Any:
    """取字段，支持别名；缺失即报错并点名。"""
    for name in (key, *alias):
        if name in body and body[name] not in (None, "", []):
            return body[name]
    raise _BadRequest(f"缺少字段 {key}" + (f"（或 {list(alias)}）" if alias else ""))


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@app.exception_handler(_BadRequest)
async def _bad_request_handler(request: Request, exc: _BadRequest) -> JSONResponse:
    return JSONResponse(
        {"error": "bad_request", "detail": str(exc), "friendly": f"请求参数有误：{exc}"},
        status_code=400,
    )


class _CodedError(Exception):
    """带机器可读错误码的失败（``error`` 字段供前端/脚本分支，``detail`` 给人看）。

    与 ``{"error": "invalid_credentials"}`` 等既有响应同一形态；
    只在"同一状态码下需要区分原因"的端点使用，避免满项目撒错误码。
    """

    def __init__(self, code: str, detail: str, status: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


@app.exception_handler(_CodedError)
async def _coded_error_handler(request: Request, exc: _CodedError) -> JSONResponse:
    return JSONResponse(
        {"error": exc.code, "detail": exc.detail, "friendly": exc.detail},
        status_code=exc.status,
    )


# ═══════════════════════════════════════
# 通用：额度与身份
# ═══════════════════════════════════════

def _guard_quota(request: Request) -> None:
    """生成类端点调模型前先记一次额度。超限抛 :class:`QuotaExceeded` → 429。"""
    client = request.client
    ip = client.host if client else ""
    quota.check_and_consume(ip or "unknown")


def _identity(request: Request, claimed: str = "") -> str:
    """当前身份。``claimed`` 与会话不一致 → 403（不静默顶替）。

    门控只挡匿名；挡不住"登录的 A 传 username=B" —— 那一步在这里。
    """
    from src.api.guard import IdentityMismatch

    try:
        return resolve_user(request, claimed)
    except IdentityMismatch as exc:
        raise HTTPException(status_code=403, detail=f"身份不一致：{exc}") from exc


def _who() -> str:
    """当前请求账户（中间件已注入上下文）。"""
    from src.context import get_current_account

    return (get_current_account() or "").strip()


# ═══════════════════════════════════════
# 数据文件：掌握度（data/mastery.json）
# ═══════════════════════════════════════
# 真正的读写逻辑在 ``src/personalization/mastery_store.py``（唯一入口）——
# Harness 的 student.analyze_progress handler 也要读同一份掌握度，
# 若这里再留一份路径逻辑就会漂移。下面四个函数只做「模块异常 → HTTP 语义」的翻译。

def _mastery_path() -> Path:
    from src.personalization import mastery_store

    return mastery_store.path()


def _mastery_load() -> dict[str, Any]:
    from src.personalization import mastery_store

    try:
        return mastery_store.load()
    except mastery_store.MasteryFileCorrupt as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _mastery_save(data: dict[str, Any]) -> None:
    from src.personalization import mastery_store

    mastery_store.save(data)


def _mastery_map() -> dict[str, float]:
    from src.personalization import mastery_store

    try:
        return mastery_store.as_map()
    except mastery_store.MasteryFileCorrupt as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ═══════════════════════════════════════
# 课表桥接（进程内）
# ═══════════════════════════════════════

def _bridge(method: str, path: str, *, params: dict | None = None, body: dict | None = None):
    """进程内调用课表 ``/agent-bridge/*``，返回 ``(status, payload)``。

    用 ``asyncio.to_thread`` 包着调 —— 桥接内部是同步 Django Client，
    直接在事件循环里跑会阻塞整个服务。
    """
    from src import timetable_embed

    return timetable_embed.call_bridge(
        method,
        path,
        params=params,
        json_body=body,
        token=settings.agent_bridge_token,
    )


async def _bridge_async(method: str, path: str, *, params=None, body=None):
    import asyncio

    return await asyncio.to_thread(_bridge, method, path, params=params, body=body)


def _reason(exc: BaseException) -> str:
    """把异常压成一句可读原因（HTTPException 取 detail，其余取类型+消息）。"""
    detail = getattr(exc, "detail", None)
    if detail:
        return str(detail)
    return f"{type(exc).__name__}: {exc}"


def _bridge_error(status: int, payload: dict) -> HTTPException:
    """把桥接错误转成带原因的 HTTPException（不吞掉课表侧的说明）。"""
    code = payload.get("error") or "bridge_error"
    detail = payload.get("detail") or payload.get("friendly") or f"课表桥接返回 {status}"
    return HTTPException(status_code=502 if status >= 500 else status, detail=f"{code}: {detail}")


async def _timetable_courses(username: str, semester: str = "") -> list[dict]:
    params = {"username": username}
    if semester:
        params["semester"] = semester
    status, payload = await _bridge_async("GET", "courses", params=params)
    if status != 200:
        raise _bridge_error(status, payload)
    return payload.get("courses") or []


def _grid_of(courses: list[dict], semester: str = ""):
    from src.scheduling.slots import TimeGrid

    return TimeGrid.from_courses(courses, semester=semester)


# ═══════════════════════════════════════
# 页面
# ═══════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def home():
    return _page("home.html")


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return _page("login.html")


@app.get("/console", response_class=HTMLResponse)
async def console_page():
    return _page("console.html")


@app.get("/workspace", response_class=HTMLResponse)
async def workspace_page():
    return _page("workspace.html")


@app.get("/timetable")
async def timetable_page():
    """课表入口 —— **直接进课表子系统**（2026-10-25 定稿）。

    此前这里渲染 `frontend/timetable.html`，即"智能体侧的课表页"：它靠
    `/api/timetable/grid` 取数、自己重画一遍周视图。一体化之后课表已经是
    进程内的子系统（`/timetable/*`，Django），于是同一个"我的课表"存在**两套界面**：
    从控制台进看到的是一套，从课表入口进看到的是另一套，同一个学生两种观感。

    现在只保留一套：`/timetable` 恒 302 到 `/timetable/schedule/`。
    会话不必在这里处理 —— 门控（`src/api/guard.py`）对 `/timetable/` 子路径
    本来就做「agent 会话 → Django 会话」的免密票据自动转发，
    未登录则先被门控 302 到 `/login?next=/timetable`。
    """
    return RedirectResponse("/timetable/schedule/", status_code=302)


@app.get("/health")
async def health():
    return {"status": "ok", "time": datetime.now().isoformat(timespec="seconds")}


# ═══════════════════════════════════════
# 认证
# ═══════════════════════════════════════

class LoginBody(BaseModel):
    username: str = ""
    password: str = ""
    #: 登录成功后回跳的站内目标（门控 302 会带上 ?next=...）
    next: str = ""


def _safe_next(raw: str) -> str:
    """站内相对路径才放行（与前端 login.js 的 readNext 同一条口径）。"""
    raw = (raw or "").strip()
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/console"
    return raw


@app.post("/api/auth/login")
async def auth_login(body: LoginBody, request: Request):
    """登录：**由智能体自己的账户库判定**，课表不参与身份判定（P1）。"""
    from src.auth import store

    username = (body.username or "").strip()
    password = body.password or ""
    if not username or not password:
        return JSONResponse(
            {"error": "missing_credentials", "detail": "账号与密码都不能为空",
             "friendly": "请填写账号与密码"},
            status_code=400,
        )

    try:
        total = store.count()
    except Exception as exc:  # noqa: BLE001 - 库不可用要说清楚
        return JSONResponse(
            {"error": "accounts_unavailable", "detail": f"账户库不可用：{exc}",
             "friendly": "账户库暂时不可用，请稍后再试"},
            status_code=503,
        )

    if total == 0:
        return JSONResponse(
            {
                "error": "accounts_empty",
                "detail": "账户库为空，请先运行 scripts/migrate_accounts.py 迁移存量账号",
                "friendly": "系统里还没有任何账户，请先迁移账号",
            },
            status_code=400,
        )

    account = None
    try:
        account = store.verify(username, password, upgrade_hash=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"账户校验异常：{exc}")

    if account is None:
        # 密码错与用户不存在**返回同一句话**：否则等于提供账号枚举接口
        return JSONResponse(
            {
                "error": "invalid_credentials",
                "detail": "账号或密码不正确",
                "friendly": "账号或密码不正确",
            },
            status_code=401,
        )

    token = kexi_session.issue(
        account["username"],
        account.get("nickname") or account["username"],
        account.get("role") or "student",
    )
    response = JSONResponse(
        {
            "ok": True,
            "username": account["username"],
            "nickname": account.get("nickname") or account["username"],
            "role": account.get("role") or "student",
            # 回跳目标以请求体的 next 为准（门控 302 带过来的），缺省才落 /console。
            # 曾经写死 /console，导致「匿名访问 /timetable/schedule/ → 登录 → 回不到课表」。
            "redirect": _safe_next(body.next),
        }
    )
    kexi_session.set_cookie(response, token)
    logger.info(f"登录成功：{account['username']}")
    return response


@app.post("/api/auth/logout")
async def auth_logout():
    response = JSONResponse({"ok": True})
    kexi_session.clear_cookie(response)
    return response


@app.get("/api/auth/me")
async def auth_me(request: Request):
    payload = kexi_session.parse(request.cookies.get(kexi_session.COOKIE_NAME))
    if not payload:
        return {"logged_in": False, "username": "", "nickname": "", "role": ""}
    return {
        "logged_in": True,
        "username": payload.get("u", ""),
        "nickname": payload.get("n", ""),
        "role": payload.get("r", ""),
    }


# ═══════════════════════════════════════
# 系统聚合（控制台 KPI）
# ═══════════════════════════════════════

def _section(errors: list[str], name: str, fn):
    """取一段数据；失败时把原因记进 ``errors`` 并返回空段。

    控制台是"概览"，一段挂掉不该让整页 500 —— 但**必须**在 ``errors`` 里
    写清哪一段、为什么，否则界面会把"取数失败"显示成"没有数据"。
    """
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[system/stats] {name} 取数失败：{exc}")
        errors.append(f"{name}: {type(exc).__name__}: {exc}")
        return {}


@app.get("/api/system/stats")
async def system_stats():
    from src.knowledge_graph.builder import kg_builder

    errors: list[str] = []

    kg = _section(errors, "kg", lambda: {
        "nodes": len(kg_builder.get_all_nodes()),
        "edges": kg_builder.graph.number_of_edges(),
        "chapters": len(kg_builder.chapter_names()),
    })

    def _rag():
        from src.rag.store import VectorStore

        return VectorStore().get_stats()

    rag = _section(errors, "rag", _rag)

    def _memory():
        from src.personalization.memory_scheduler import ebbinghaus

        mastery = _mastery_map()
        total = len(kg_builder.get_all_nodes())
        rate = (sum(mastery.values()) / total) if total else 0.0
        return {
            "total_knowledge_points": total,
            "mastery_rate": round(rate, 4),
            "mastered_count": sum(1 for v in mastery.values() if v >= 0.7),
            "today_reviews": len(ebbinghaus.due_reviews()),
        }

    memory = _section(errors, "memory", _memory)

    def _harness():
        from src.harness.approval_gate import approval_gate

        return {
            "pending_approvals": len(approval_gate.get_pending()),
            "approval_history": len(approval_gate.get_history()),
            "skills": len(__import__("src.harness.skill_registry", fromlist=["skill_registry"]).skill_registry.list_all()),
        }

    harness = _section(errors, "harness", _harness)

    def _quota():
        return quota.snapshot()

    return {
        "errors": errors,
        "kg": kg,
        "rag": rag,
        "memory": memory,
        "harness": harness,
        "quota": _section(errors, "quota", _quota),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


# ═══════════════════════════════════════
# 知识图谱
# ═══════════════════════════════════════

@app.get("/api/kg/stats")
async def kg_stats():
    from src.knowledge_graph.builder import kg_builder

    return {
        "nodes": len(kg_builder.get_all_nodes()),
        "edges": kg_builder.graph.number_of_edges(),
        "chapters": kg_builder.chapter_names(),
    }


@app.post("/api/kg/path")
async def kg_path(request: Request):
    """到某目标知识点的学习路径。``target`` 可用 id 或名称。"""
    from src.knowledge_graph.builder import kg_builder
    from src.knowledge_graph.query import kg_query

    body = await _body(request)
    target = str(_need(body, "target", alias=("node_id", "topic"))).strip()
    node = kg_builder.get_node(target) or kg_builder.find_by_name(target)
    if node is None:
        raise HTTPException(status_code=404, detail=f"知识图谱里没有「{target}」")

    mastered = body.get("mastered") or []
    path = kg_query.get_learning_path({str(m) for m in mastered}, node.id)
    return {
        "target": node.id,
        "path": [
            {"id": n.id, "name": n.name, "chapter": n.chapter,
             "difficulty": n.difficulty, "minutes": int(round(n.estimated_hours * 60))}
            for n in path
        ],
    }


# ═══════════════════════════════════════
# 工作台：对话 / 出题 / 辅导
# ═══════════════════════════════════════

class AskBody(BaseModel):
    input: str = ""
    question: str = ""
    role: str = "student"
    topic: str = ""
    history: list[dict[str, Any]] = Field(default_factory=list)


@app.post("/api/chat/ask")
async def chat_ask(body: AskBody, request: Request):
    """工作台追问：按角色选 Agent，走同一条 LLM 出口。"""
    _guard_quota(request)
    text = (body.input or body.question or "").strip()
    if not text:
        raise _BadRequest("缺少字段 input（问题正文）")

    from src.agents.student_agent import StudentAgent

    agent = StudentAgent()
    reply = await agent.socratic_guide(student_question=text, topic=body.topic)
    return {"ok": True, "role": "student", "reply": reply}


@app.post("/api/student/practice")
async def student_practice(body: dict[str, Any], request: Request):
    _guard_quota(request)
    from src.agents.student_agent import StudentAgent

    topic = str(_need(body, "topic", alias=("node", "knowledge_point"))).strip()
    count = _as_int(body.get("count"), 5)
    difficulty = str(body.get("difficulty") or "adaptive")
    agent = StudentAgent()
    return await agent.generate_practice(
        topic=topic, count=count, difficulty=difficulty,
        with_hints=bool(body.get("with_hints", True)),
    )


@app.post("/api/student/tutor")
async def student_tutor(body: dict[str, Any], request: Request):
    _guard_quota(request)
    from src.agents.student_agent import StudentAgent

    question = str(_need(body, "question", alias=("input", "text"))).strip()
    agent = StudentAgent()
    reply = await agent.socratic_guide(
        student_question=question,
        topic=str(body.get("topic") or ""),
        student_level_hint=str(body.get("level") or ""),
        conversation_history=body.get("history") or None,
    )
    return {"ok": True, "reply": reply}


class RagBody(BaseModel):
    query: str = ""
    top_k: int = 5
    chapter: str = ""


@app.post("/api/rag/search")
async def rag_search(body: RagBody, request: Request):
    """语义检索。语料是本地教学文档；**检索不到就如实说空**。"""
    _guard_quota(request)
    query = (body.query or "").strip()
    if not query:
        raise _BadRequest("缺少字段 query")

    from src.rag.retriever import Retriever

    retriever = Retriever()
    hits = retriever.search(query, top_k=max(1, int(body.top_k or 5)),
                            chapter=(body.chapter or None))
    # stats 供工作台「语料块 N」胶囊显示（前端 rag.stats.total_documents）
    try:
        stats = retriever.get_stats()
    except Exception:  # noqa: BLE001 —— 统计失败不该让检索本身失败
        stats = {}
    return {"ok": True, "query": query, "count": len(hits), "results": hits, "stats": stats}


# ═══════════════════════════════════════
# Harness 编排（HTTP + WebSocket）
# ═══════════════════════════════════════

class ExecuteBody(BaseModel):
    input: str = ""
    role: str = "student"
    auto_approve_readonly: bool = True


@app.post("/api/harness/execute")
async def harness_execute(body: ExecuteBody, request: Request):
    """自然语言执行入口。**生成类端点的额度闸门就在这里**。"""
    _guard_quota(request)
    text = (body.input or "").strip()
    if not text:
        raise _BadRequest("缺少字段 input")

    from src.harness.orchestrator import harness
    from src.llm.schemas import UserRole

    try:
        role = UserRole(body.role or "student")
    except ValueError:
        role = UserRole.STUDENT

    report = await harness.execute(
        text, user_role=role, auto_approve_readonly=bool(body.auto_approve_readonly)
    )
    payload = report.model_dump(mode="json")

    # 暂停等审批时，把**待办单本身**一并下发。
    # 2026-11-03 实测：这里原来只回报告，前端 HTTP 回落分支写的是
    # ``if (body.status === 'awaiting_approval' && body.approval)`` —— 该条件
    # 永远为假，于是控制台的审批卡在 HTTP 路径下**从不出现**：学生只看到状态
    # 「等待确认」，没有任何可点的按钮。审批请求 id 只出现在 summary 的散文里，
    # 机器读不到，等于让人自己去翻日志。
    # 形状追加（不改原有键），WS 路径的 ``approval_required`` 事件与此同源。
    if report.status == "awaiting_approval":
        from src.harness.approval_gate import approval_gate

        paused = harness.get_paused(report.plan_id)
        request_id = getattr(paused, "request_id", "") if paused is not None else ""
        approval = approval_gate.get_request(request_id) if request_id else None
        if approval is None:
            # 找不到待办单要如实说，不能装作没这回事
            payload["approval"] = None
            payload.setdefault("warnings", []).append(
                "执行已暂停但未找到对应审批请求（可能已过期）"
            )
        else:
            payload["approval"] = approval.model_dump(mode="json")
    return payload


@app.websocket("/ws/harness")
async def ws_harness(ws: WebSocket):
    """实时进度流。**先自查会话**：HTTP 中间件不经过 WS 握手。"""
    payload = kexi_session.parse(ws.cookies.get(kexi_session.COOKIE_NAME))
    if not payload:
        # 先 accept 再以 4401 关闭：客户端要的是「连上后被明确拒绝」这个信号，
        # 直接在 accept 前 close 会让部分客户端只看到一个笼统的握手失败。
        await ws.accept()
        await ws.close(code=4401)
        return

    await ws.accept()
    try:
        message = await ws.receive_json()
    except (WebSocketDisconnect, ValueError):
        await ws.close()
        return

    text = str((message or {}).get("input") or "").strip()
    if not text:
        await ws.send_json({"type": "error", "data": {"detail": "缺少 input"}})
        await ws.close()
        return

    from src.context import reset_current_account, set_current_account
    from src.harness.orchestrator import harness
    from src.llm.schemas import UserRole

    role_raw = str((message or {}).get("role") or "student")
    try:
        role = UserRole(role_raw)
    except ValueError:
        role = UserRole.STUDENT

    token = set_current_account(payload.get("u", ""))
    try:
        async for event in harness.execute_stream(text, user_role=role):
            await ws.send_json(event)
    except WebSocketDisconnect:
        logger.info("WS 客户端提前断开")
    except Exception as exc:  # noqa: BLE001 - 出错要推给前端，不是静默关闭
        logger.error(f"WS 执行失败：{exc}")
        try:
            await ws.send_json({"type": "error", "data": {"detail": str(exc)}})
        except RuntimeError:
            pass
    finally:
        reset_current_account(token)
        try:
            await ws.close()
        except RuntimeError:
            pass


# ═══════════════════════════════════════
# 学生：知识点 / 掌握度 / 复习 / 学习会话
# ═══════════════════════════════════════

@app.get("/api/student/knowledge-points")
async def knowledge_points():
    from src.knowledge_graph.builder import kg_builder

    nodes = [
        {
            "id": node.id,
            "name": node.name,
            "chapter": node.chapter,
            "estimated_hours": node.estimated_hours,
        }
        for node in kg_builder.get_all_nodes()
    ]
    return {"ok": True, "count": len(nodes), "nodes": nodes}


@app.get("/api/student/mastery")
async def mastery_state():
    data = _mastery_load()
    return {
        "ok": True,
        "mastery": data.get("mastery") or {},
        "applied": data.get("applied") or [],
        "count": len(data.get("mastery") or {}),
    }


def _evidence_score(raw: Any, where: str) -> float:
    """把一次录入的分数归一成 0~1。

    两套口径并存是刻意的：界面让人按百分制填（"85"），脚本与旧调用方按比例填
    （"0.85"）。规则只有一条且要能对用户讲清楚：
    **``<=1`` 当比例，``>1`` 当百分制**。因此 ``0.5`` 一律理解为 50%，
    想表达"半分"没有场景，不值得为它引入歧义。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise _BadRequest(f"{where}：score 必须是数字（收到 {raw!r}）") from None
    if value < 0:
        raise _BadRequest(f"{where}：score 不能为负（收到 {raw!r}）")
    if value > 100:
        raise _BadRequest(f"{where}：score 超过 100（收到 {raw!r}）")
    return round(value / 100.0, 4) if value > 1 else round(value, 4)


def _resolve_kg_node(text: str):
    """把用户写的知识点名解析成图谱节点。

    三级：**id → 名称精确 → 名称相似**。相似度复用 ``align.name_similarity``
    （全项目同一套「完全一致 1.0 / 互相包含 0.85 / 其余 difflib」口径），
    且只在 ``>=0.85`` 时才认 —— 拿宽松判定当校验会把掌握度写到错的知识点上。
    返回 ``(node, suggest_name)``；认不出来时 node 为 None，suggest 给最接近的一个。
    """
    from src.knowledge_graph.builder import kg_builder
    from src.scheduling.align import name_similarity, normalize_course_name

    key = (text or "").strip()
    if not key:
        return None, None

    node = kg_builder.get_node(key) or kg_builder.find_by_name(key)
    if node is not None:
        return node, None

    target = normalize_course_name(key)
    best, best_score = None, 0.0
    for candidate in kg_builder.get_all_nodes():
        score = name_similarity(target, normalize_course_name(candidate.name or ""))
        if score > best_score:
            best, best_score = candidate, score
    if best is not None and best_score >= 0.85:
        return best, None
    return None, (best.name if best is not None else None)


#: 新证据在一次录入里占的权重（指数滑动，不是覆盖）。
#: 单条与批量两条路径共用，避免"同一件事两处各写一个数"。
_EVIDENCE_ALPHA = 0.6


def _apply_evidence_batch(items: list, body: dict[str, Any], claimed: str) -> dict[str, Any]:
    """批量录入：认得出的写、认不出的**如实回报**（不猜、也不静默丢）。

    与单条路径的差别只在"如何定位知识点"：界面让人写名字，所以这里允许标签，
    并逐条回 ``before/after`` 供界面展示"这次到底改了什么"。
    认不出的进 ``unmapped`` 且**不写入** —— 宁可少写一条，也不要把分数记到
    一个只是名字有点像的知识点上。
    """
    if not items:
        raise _BadRequest("items 不能为空")

    default_source = str(body.get("source") or "self_report")
    data = _mastery_load()
    changes: list[dict[str, Any]] = []
    unmapped: list[dict[str, Any]] = []

    for index, raw in enumerate(items, 1):
        where = f"第 {index} 条"
        if not isinstance(raw, dict):
            raise _BadRequest(f"{where}：必须是对象")

        label = str(
            raw.get("node_id") or raw.get("knowledge_point") or raw.get("topic")
            or raw.get("label") or raw.get("name") or ""
        ).strip()
        if not label:
            raise _BadRequest(f"{where}：缺少知识点（label 或 node_id）")

        node, suggest = _resolve_kg_node(label)
        if node is None:
            unmapped.append({
                "label": label,
                "reason": "知识图谱里没有对应的知识点",
                "suggest": suggest,
            })
            continue

        score = _evidence_score(raw.get("score"), where)
        source = str(raw.get("source") or default_source)
        old = float((data["mastery"] or {}).get(node.id, 0.0) or 0.0)
        new = round(old * (1 - _EVIDENCE_ALPHA) + score * _EVIDENCE_ALPHA, 4)
        data["mastery"][node.id] = new
        data["applied"].append({
            "node_id": node.id,
            "node_name": node.name,
            "score": round(score, 4),
            "source": source,
            "before": round(old, 4),
            "after": new,
            "at": datetime.now().isoformat(timespec="seconds"),
            "by": _who() or claimed,
        })
        changes.append({
            "label": label,
            "node_id": node.id,
            "node_name": node.name,
            "score": round(score, 4),
            "source": source,
            "before": round(old, 4),
            "after": new,
        })

    if changes:
        _mastery_save(data)

    summary = f"已录入 {len(changes)} 条"
    if unmapped:
        summary += f"，另有 {len(unmapped)} 条没对上（未写入）"
    return {
        "ok": True,
        "applied": len(changes),
        "changes": changes,
        "unmapped": unmapped,
        "summary": summary,
    }


@app.post("/api/student/mastery/apply-evidence")
async def mastery_apply_evidence(body: dict[str, Any], request: Request):
    """录入成绩（作业/自测/自填）→ 回写掌握度。

    用**指数滑动**而不是覆盖：一次小测失手不该把"已掌握"打成"没学过"。

    两种载荷，同一套写入逻辑：
      * 单条（历史契约）：``{node_id|knowledge_point|topic, score, source}``
        → 回 ``{ok, node_id, before, after}``，找不到节点 404。
      * 批量（界面用的那条）：``{items:[{label|node_id, score, source}], source}``
        → 回 ``{ok, applied, changes, unmapped, summary}``；认不出的标签**不写**
        而是进 ``unmapped``，界面据此告诉学生"这条没对上"。
        界面发 ``{items:[...]}`` 而这里只认 ``node_id`` 曾经导致整块录入 400
        （2026-10-26 修）。
    """
    claimed = str(body.get("username") or "")
    _identity(request, claimed)

    from src.knowledge_graph.builder import kg_builder

    items = body.get("items")
    if isinstance(items, list):
        return _apply_evidence_batch(items, body, claimed)

    node_key = str(_need(body, "node_id", alias=("knowledge_point", "topic"))).strip()
    node = kg_builder.get_node(node_key) or kg_builder.find_by_name(node_key)
    if node is None:
        raise HTTPException(status_code=404, detail=f"知识图谱里没有「{node_key}」")

    score = _evidence_score(body.get("score"), "本条")
    source = str(body.get("source") or "self_report")
    alpha = _EVIDENCE_ALPHA  # 新证据权重

    data = _mastery_load()
    old = float((data["mastery"] or {}).get(node.id, 0.0) or 0.0)
    new = round(old * (1 - alpha) + score * alpha, 4)
    data["mastery"][node.id] = new
    data["applied"].append(
        {
            "node_id": node.id,
            "node_name": node.name,
            "score": round(score, 2),
            "source": source,
            "before": round(old, 4),
            "after": new,
            "at": datetime.now().isoformat(timespec="seconds"),
            "by": _who() or claimed,
        }
    )
    _mastery_save(data)
    logger.info(f"掌握度回写：{node.id} {old:.2f} → {new:.2f}（{source}）")
    return {"ok": True, "node_id": node.id, "before": round(old, 4), "after": new}


@app.post("/api/student/mastery/apply-reviews")
async def mastery_apply_reviews(body: dict[str, Any], request: Request):
    """把复习记忆里的得分一次性回写成掌握度。"""
    _identity(request, str(body.get("username") or ""))
    from src.personalization.memory_scheduler import ebbinghaus

    node_ids = body.get("node_ids") or []
    snapshot = ebbinghaus.snapshot()
    if not node_ids:
        node_ids = list(snapshot)

    data = _mastery_load()
    applied: list[dict[str, Any]] = []
    for node_id in node_ids:
        entry = snapshot.get(str(node_id))
        if not entry:
            continue
        history = entry.get("review_history") or []
        if not history:
            continue
        score = float(history[-1].get("score") or 0.0)
        old = float((data["mastery"] or {}).get(str(node_id), 0.0) or 0.0)
        new = round(old * 0.4 + score * 0.6, 4)
        data["mastery"][str(node_id)] = new
        applied.append({"node_id": node_id, "before": round(old, 4), "after": new})
        data["applied"].append(
            {
                "node_id": node_id,
                "score": round(score, 2),
                "source": "review",
                "before": round(old, 4),
                "after": new,
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": _who(),
            }
        )
    _mastery_save(data)
    return {"ok": True, "applied": applied, "count": len(applied)}


@app.post("/api/student/reviews-today")
async def reviews_today():
    from src.personalization.memory_scheduler import ebbinghaus

    due = ebbinghaus.due_reviews()
    return {
        "ok": True,
        "count": len(due),
        "reviews": due,
        "intervals_days": list(__import__(
            "src.personalization.memory_scheduler", fromlist=["REVIEW_INTERVALS_DAYS"]
        ).REVIEW_INTERVALS_DAYS),
    }


def _study_guard(session: dict[str, Any] | None = None) -> dict[str, Any]:
    """计时面板要用的门槛与配额 —— 全部取自 ``study_session``，不另立数。

    ``required_minutes`` 是**判定实际使用的门槛**（由知识点学时推导），
    不是学生自己声明的计划时长 —— 两者曾经共用一个键，界面画的分母
    （计划 1 分钟）与判定用的门槛（30 分钟）对不上，学生会看到"已达标"却被拒。
    学生声明值改走 ``planned_minutes``，语义分开。
    """
    from src.personalization import study_session

    node_id = str((session or {}).get("node_id") or "")
    required = 0.0
    if node_id:
        try:
            required = float(study_session.guard_for_node(node_id).required_minutes)
        except Exception:  # noqa: BLE001 - 知识点已从图谱移除时不给分母，但不禁用计时
            required = 0.0
    return {
        "required_minutes": required,
        "planned_minutes": float((session or {}).get("planned_minutes") or 0.0),
        "min_content_chars": study_session.MIN_CONTENT_CHARS,
        "max_session_minutes": study_session.MAX_SESSION_MINUTES,
        "daily_cap_minutes": study_session.DAILY_CAP_MINUTES,
        "stale_hours": study_session.STALE_HOURS,
    }


def _running_session(node_id: str = "") -> dict[str, Any] | None:
    """未结束的会话；给了 ``node_id`` 就只找这个知识点的。"""
    from src.personalization import study_session

    rows = study_session.pending_sessions()
    if node_id:
        rows = [r for r in rows if str(r.get("node_id") or "") == node_id]
    return rows[0] if rows else None


def _session_id_from(body: dict[str, Any]) -> str:
    """``session_id`` 或 ``node_id`` 都收 —— 界面只知道「我在学哪个知识点」。

    曾经只认 ``session_id``，而界面手里从来没有它（开始接口的返回值界面按
    ``pending`` 读），于是「结束」「放弃」一律 400（2026-10-26 修）。
    """
    sid = str(body.get("session_id") or body.get("id") or "").strip()
    if sid:
        return sid
    node_id = str(body.get("node_id") or body.get("knowledge_point") or "").strip()
    if node_id:
        row = _running_session(node_id)
        if row is not None:
            return str(row.get("id") or "")
    return ""


@app.post("/api/student/study-session/start")
async def study_session_start(body: dict[str, Any], request: Request):
    _identity(request, str(body.get("username") or ""))
    from src.personalization import study_session

    node_key = str(_need(body, "node_id", alias=("knowledge_point", "topic"))).strip()
    from src.knowledge_graph.builder import kg_builder

    node = kg_builder.get_node(node_key) or kg_builder.find_by_name(node_key)
    if node is None:
        raise HTTPException(status_code=404, detail=f"知识图谱里没有「{node_key}」")

    result = study_session.start_session(
        node.id, planned_minutes=body.get("planned_minutes")
    )
    # ⚠️ 不要把 result 整个当成 session —— 它是 {ok, pending, guard, message, ...}，
    # 包一层会让 session.id 变成 None，于是「结束/放弃」拿不到会话 id 一路 404。
    # 这里原样透出 result（ok/conflict/cooldown/resumed 都在里面），
    # 只额外给 session 一个与 /pending 端点一致的别名。
    pending = result.get("pending")
    return {
        **result,
        "session": pending,
        "guard": {**(result.get("guard") or {}), **_study_guard(pending)},
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }


@app.post("/api/student/study-session/finish")
async def study_session_finish(body: dict[str, Any], request: Request):
    """结束计时。**门槛是正常的门，不是错误** —— 没到门槛回 200 + ok=false。

    这样界面能说「还差一点，接着学」，而不是甩一条红色报错。
    """
    _identity(request, str(body.get("username") or ""))
    from src.personalization import study_session
    from src.personalization.memory_scheduler import ebbinghaus

    content = str(body.get("content") or body.get("note") or "")
    session_id = _session_id_from(body)
    if not session_id:
        raise HTTPException(
            status_code=404,
            detail="没有正在计时的学习会话（先点「开始计时」）",
        )

    if len(content.strip()) < study_session.MIN_CONTENT_CHARS:
        row = _running_session()
        return {
            "ok": False,
            "session": row,
            "pending": row,
            "guard": _study_guard(row),
            "verdict": {"level": "content", "keep_pending": True},
            "message": (
                f"学习产物不足（至少 {study_session.MIN_CONTENT_CHARS} 个字符），"
                "这次先不计入时长；写两句笔记再点结束。"
            ),
        }

    try:
        result = study_session.finish_session(
            # 端点手里是会话 id（界面按 pending.id 回传），按 id 对账；
            # 传成 node_key 会被判成"记到别的知识点上了"
            session_id=session_id,
            content=content,
            note=str(body.get("note") or ""),
        )
    except study_session.StudySessionError as exc:
        # 会话失效（关掉页面忘了结束）/ 已被结束：都不是"可以接着学"的状态
        return {
            "ok": False,
            "session": None,
            "pending": _running_session(),
            "guard": _study_guard(),
            "verdict": {"level": "expired", "keep_pending": False},
            "message": str(exc),
        }

    # finish_session 返回 {ok, session, verdict, guard, mastery, message} ——
    # 会话行在 session 里，不在顶层（把顶层当行取 node_id 会直接 KeyError）
    row = result.get("session") or {}
    verdict = result.get("verdict") or {}

    node_id = str(row.get("node_id") or "")
    if node_id:
        # 学习即复习：记一次「学过」，让明天的复习清单里出现它
        ebbinghaus.record_learning(node_id)

    minutes = row.get("minutes")
    message = f"这次计入 {minutes} 分钟"
    if verdict.get("capped"):
        message += (
            f"（本次实际停留 {verdict.get('elapsed_minutes')} 分钟，已按单日/跨度上限截断）"
        )
    return {
        **result,
        "session": row,
        "pending": None,
        "guard": {**(result.get("guard") or {}), **_study_guard(row)},
        "message": message,
    }


@app.post("/api/student/study-session/cancel")
async def study_session_cancel(body: dict[str, Any], request: Request):
    _identity(request, str(body.get("username") or ""))
    from src.personalization import study_session

    session_id = _session_id_from(body)
    if not session_id:
        raise HTTPException(status_code=404, detail="没有正在计时的学习会话")
    try:
        # cancel_session 返回的是 {ok, session} 信封，会话行在 session 里
        result = study_session.cancel_session(session_id)
    except study_session.StudySessionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    row = (result or {}).get("session") or {}
    return {
        "ok": True,
        "session": row,
        "pending": None,
        "guard": _study_guard(),
        "message": "已放弃这次计时（不计入学时）。",
    }


@app.get("/api/student/study-session/pending")
async def study_session_pending():
    from src.personalization import study_session

    rows = study_session.pending_sessions()
    head = rows[0] if rows else None
    return {
        "ok": True,
        "count": len(rows),
        "session": head,
        # 界面读 pending / guard（刷新后恢复秒表与门槛）
        "pending": head,
        "guard": _study_guard(head),
        "sessions": rows,
        "thresholds": {
            "min_content_chars": study_session.MIN_CONTENT_CHARS,
            "max_session_minutes": study_session.MAX_SESSION_MINUTES,
            "daily_cap_minutes": study_session.DAILY_CAP_MINUTES,
        },
    }


# ═══════════════════════════════════════
# 学生：学习方案 / 推荐 / 风险 / 路径
# ═══════════════════════════════════════

def _plan_request(body: dict[str, Any]) -> dict[str, Any]:
    """把请求体归一成 ``study_planner.plan`` 的关键字参数。

    字段名容错（``goal`` / ``goal_text`` / ``target`` 都认），
    因为 openapi 没有字段 schema，前端内联脚本又在事故中丢失。
    """
    return {
        "goal_text": str(body.get("goal") or body.get("goal_text") or ""),
        "goal_id": str(body.get("goal_id") or ""),
        "weeks_remaining": _as_int(body.get("weeks_remaining"), 8),
        "hours_per_day": _as_float(body.get("hours_per_day"), settings.default_hours_per_day),
        "session_minutes": _as_int(body.get("session_minutes"), settings.period_minutes),
        "study_days": body.get("study_days") or None,
        "pace": str(body.get("pace") or "spread"),
    }


@app.get("/api/student/study-plan/goals")
async def study_plan_goals():
    from src.knowledge_graph.builder import kg_builder
    from src.personalization.goal_anchor import list_profiles

    profiles = [p.to_dict() for p in list_profiles()]
    total_hours = round(
        sum(n.estimated_hours for n in kg_builder.get_all_nodes()), 2
    )
    return {
        "count": len(profiles),
        "goals": profiles,
        "graph": {"nodes": len(kg_builder.get_all_nodes()), "hours": total_hours},
    }


async def _base_semester(identity: str, wanted: str = "") -> str:
    """解析基准学期：给了就用，没给就按 ``rank_semesters`` 自动选一个。

    学期选择的唯一来源是 ``scheduling.slots.rank_semesters``（课程数优先、新旧次之），
    与 ``/api/courses/align``、``/api/timetable/grid`` 同一套规则。

    2026-11-02 修：这里原本直接把请求里的空串透传下去 —— 于是方案的
    ``semester`` 恒为空，而 ``/study-plan/apply`` 又强制要求它，
    界面上的「填入我的课表」**永远 400**（真实点击路径实测）。
    """
    if wanted:
        return wanted
    from src.scheduling.slots import rank_semesters

    try:
        rows = await _timetable_courses(identity, "")
    except Exception:  # noqa: BLE001 —— 课表不可用时由调用方决定怎么降级
        return ""
    return next((r["semester"] for r in rank_semesters(rows) if r.get("valid")), "")


async def _build_plan(
    identity: str, body: dict[str, Any]
) -> tuple[Any, str, list[str]]:
    """「解析学期 → 读课表 → 建时间格 → 排方案」的**唯一实现**。

    ``/study-plan``（看方案）与 ``/study-plan/apply``（写课表）必须算出同一份计划：
    两边各写一遍时，预览里的格子是**不含上课占用**排出来的，写进课表就会
    压到正课上 —— 而学生看到的预览却像是避开了。返回 ``(plan, semester, notes)``。
    """
    from src.personalization.study_planner import study_planner

    params = _plan_request(body)
    semester = await _base_semester(identity, str(body.get("semester") or "").strip())
    grid = None
    notes: list[str] = []
    try:
        courses = await _timetable_courses(identity, semester)
        grid = _grid_of(courses, semester)
    except Exception as exc:  # noqa: BLE001
        # 课表子系统缺失/未初始化/桥接异常都走这里。**不吞掉原因**：
        # 方案照常生成，但必须让学生知道"这份计划没扣掉上课时间"。
        notes.append(f"课表不可用（{_reason(exc)}），本方案只按每日上限排，未扣除上课占用")

    plan = study_planner.plan(mastery=_mastery_map(), semester=semester, grid=grid, **params)
    if not plan.semester:
        # 时间格自带学期时以它为准（跨学期课表混排时它才是真实的那个）
        plan.semester = str((plan.grid or {}).get("semester") or semester or "")
    return plan, (plan.semester or semester), notes


@app.post("/api/student/study-plan")
async def study_plan(body: dict[str, Any], request: Request):
    """生成学习方案。课表可用时按真实空闲格排；不可用时如实说明只按上限排。"""
    identity = _identity(request, str(body.get("username") or ""))
    plan, _semester, notes = await _build_plan(identity, body)
    result = plan.to_dict()
    if notes:
        result["notes"] = list(result.get("notes") or []) + notes
    return result


def _plan_not_ready_message(plan: Any) -> str:
    """方案不可写入时，给**能指导下一步**的一句话（而不是只报状态码）。"""
    status = str(getattr(plan, "status", "") or "")
    if status == "need_goal":
        return "还没确定目标：先在上面选一个目标，再生成方案"
    if status == "already_mastered":
        return "这个目标的知识点你已经掌握了，没有需要排进课表的时段"
    deferred = len(getattr(plan, "deferred", []) or [])
    unscheduled = len(getattr(plan, "unscheduled", []) or [])
    if status == "infeasible":
        missing = []
        if deferred:
            missing.append(f"{deferred} 个知识点排不进去")
        if unscheduled:
            missing.append(f"{unscheduled} 个没排完")
        tail = f"（{ '、'.join(missing) }）" if missing else ""
        return (
            f"学时不够，方案不完整{tail} —— 先放宽条件"
            "（多留几周，或把每天可学时长调大）再生成一次"
        )
    return f"学习方案状态为 {status or '未知'}，暂时无法写入课表"


@app.post("/api/student/study-plan/apply")
async def study_plan_apply(body: dict[str, Any], request: Request):
    """把方案里的学习格子写进真实课表（**两段式：先预览，确认后才写**）。

    写课表是有副作用的操作，与 ``/courses/link``、``/courses/create`` 同一规矩：
    没确认就不动数据。界面据此先把要改的格子摊开给学生看，点「确认填入」才落地。

    2026-11-02 修：此前端点**直接写库**，而前端一直在等 ``stage='preview'`` ——
    结果学生点一下按钮数据就变了，界面却因为拿不到 ``friendly`` 显示
    「没有可写入的格子」。契约两边各写各的，是真会改坏数据的漂移。
    同日再修：这里自己重算方案且**不带时间格**，预览的格子可能压在正课上；
    且学期只能由请求传入（界面从不传）→ 真实点击路径恒定 400。现改用
    ``_build_plan``，与 ``/study-plan`` 算同一份计划、同一个学期。
    """
    identity = _identity(request, str(body.get("username") or ""))
    from src.personalization.study_planner import sessions_to_timetable_blocks

    params = _plan_request(body)
    goal = params["goal_text"] or params["goal_id"]
    if not goal:
        raise _BadRequest("缺少字段 goal（撤销与去重都靠它）")

    plan, semester, notes = await _build_plan(identity, body)
    if not semester:
        raise _CodedError(
            "semester_unresolved",
            "读不到课表学期，无法写入学习格子（先确认课表可用，或在请求里带上 semester）",
        )
    if plan.status != "ok":
        return JSONResponse(
            {
                "error": "plan_not_ready",
                "detail": f"学习方案状态为 {plan.status}，无法写入课表",
                "friendly": _plan_not_ready_message(plan),
                "plan_status": plan.status,
                "goal_match": plan.goal_match,
                "notes": list(plan.diagnostics or []) + notes,
                "grid_available": bool(plan.grid),
            },
            status_code=409,
        )

    blocks = sessions_to_timetable_blocks([t.to_dict() for t in (plan.planned or [])])
    empty_msg = "方案里还没有排定的学习时段 —— 没有可写入的格子"
    # 时间格拿不到时，排出来的格子没扣上课占用 —— 预览里必须先说清楚，
    # 否则学生会以为「避开正课了」，写进去才发现压课。
    grid_warning = (
        "" if plan.grid
        else "；注意：本次没读到课表占用，这些格子**没有避开上课时间**，请自行核对"
    )

    # ── 第一段：预览（不确认就一个字节都不写）──
    if not body.get("confirm"):
        return {
            "ok": True,
            "stage": "preview",
            "confirm_required": True,
            "semester": semester,
            "goal": goal,
            "blocks": blocks,
            "grid_available": bool(plan.grid),
            "friendly": (
                f"将把 {len(blocks)} 个学习格子写入「{semester}」，确认后才生效{grid_warning}"
                if blocks else empty_msg
            ),
        }

    # ── 第二段：确认后写入 ──
    if not blocks:
        return {
            "ok": True,
            "stage": "committed",
            "semester": semester,
            "goal": goal,
            "blocks": [],
            "friendly": empty_msg,
        }

    status, payload = await _bridge_async(
        "POST",
        "study-blocks/create",
        body={"username": identity, "semester": semester, "goal": goal, "blocks": blocks},
    )
    if status != 200:
        raise _bridge_error(status, payload)

    # 桥接的「200」只代表请求被受理，不代表格子写进去了：
    # 它会在业务层逐条校验、把不合规的丢进 errors，并用 ok=False / written=0 表达。
    # 只看状态码就会把「一条没写入」报成「已写入 N 个」—— 2026-11-02 实测踩过。
    written = int(payload.get("written") or 0)
    errors = payload.get("errors") or []
    if payload.get("ok") is False or written == 0:
        first = str((errors[0] or {}).get("reason") or "").strip() if errors else ""
        raise _CodedError(
            "study_blocks_rejected",
            f"课表没有接受这些格子（写入 {written}/{len(blocks)} 条）"
            + (f"：{first}" if first else "，请稍后重试"),
        )

    return {
        "ok": True,
        "stage": "committed",
        "semester": semester,
        "goal": goal,
        "blocks": blocks,
        "bridge": payload,
        "friendly": (
            f"已写入 {written} 个学习格子（可用「撤销填入」整批删除）"
            if written == len(blocks)
            else f"已写入 {written}/{len(blocks)} 个学习格子"
        ),
    }


@app.post("/api/student/study-plan/undo")
async def study_plan_undo(body: dict[str, Any], request: Request):
    identity = _identity(request, str(body.get("username") or ""))
    goal = str(_need(body, "goal", alias=("goal_text",))).strip()
    # 学期缺失时按同一套规则自动选：界面在「方案没生成过」时拿不到学期，
    # 这里若直接透传空串，桥接会按「所有学期」去删 —— 撤销范围失控。
    semester = str(body.get("semester") or "").strip() or await _base_semester(identity)
    if not semester:
        raise _CodedError(
            "semester_unresolved",
            "读不到课表学期，无法撤销（先确认课表可用，或在请求里带上 semester）",
        )

    status, payload = await _bridge_async(
        "POST",
        "study-blocks/clear",
        body={"username": identity, "semester": semester, "goal": goal},
    )
    if status != 200:
        raise _bridge_error(status, payload)
    deleted = int(payload.get("deleted") or 0)
    return {
        "ok": True,
        "semester": semester,
        "goal": goal,
        "deleted": deleted,
        "bridge": payload,
        # 教务课程永远不在删除范围内，这句话要在界面上说出来
        "friendly": (
            f"已撤销 {deleted} 个学习格子（教务课程未受影响）"
            if deleted else "没有需要撤销的格子（课表未改动）"
        ),
    }


@app.post("/api/student/recommendations")
async def recommendations(body: dict[str, Any], request: Request):
    _guard_quota(request)
    from src.personalization.recommender import build_recommendations

    identity = _identity(request, str(body.get("username") or ""))
    params = _plan_request(body)

    courses: Optional[list[dict]] = None
    courses_checked = False
    grid = None
    try:
        courses = await _timetable_courses(identity, str(body.get("semester") or ""))
        courses_checked = True
        grid = _grid_of(courses, str(body.get("semester") or ""))
    except Exception as exc:  # noqa: BLE001
        logger.info(f"推荐：课表不可用（{_reason(exc)}），课程维度的依据将留空")

    return build_recommendations(
        goal_text=params["goal_text"],
        goal_id=params["goal_id"],
        mastery=_mastery_map(),
        weeks_remaining=params["weeks_remaining"],
        hours_per_day=params["hours_per_day"],
        courses=courses,
        courses_checked=courses_checked,
        grid=grid,
        limit_per_unit=_as_int(body.get("limit_per_unit"), 2),
        max_units=_as_int(body.get("max_units"), 0),
    )


@app.get("/api/student/recommendations/methods")
async def recommendation_methods():
    from src.personalization.method_library import load_methods

    methods = load_methods()
    # 类别分布与类别名一起下发：界面要按类别分组显示，不该自己再猜一遍
    kinds: dict[str, int] = {}
    labels: dict[str, str] = {}
    for method in methods:
        kinds[method.kind] = kinds.get(method.kind, 0) + 1
        if method.label:
            labels[method.kind] = method.label
    return {
        "ok": True,
        "count": len(methods),
        "kinds": kinds,
        "labels": labels,
        "methods": [method.to_dict() for method in methods],
    }


def _positive_or_none(raw: Any) -> float | None:
    """正数才返回，其余（空串 / None / 0 / 非数字）一律 None。

    用于「学生自己填的速度」这类可选输入：留空 = 没填，不能当成 0 小时/周 ——
    那会让预测直接判「来不及」，看起来像系统在冤枉人。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


@app.post("/api/student/risk-forecast")
async def risk_forecast(body: dict[str, Any], request: Request):
    _guard_quota(request)
    from src.personalization.risk_forecast import forecast

    identity = _identity(request, str(body.get("username") or ""))
    params = _plan_request(body)
    grid = None
    try:
        courses = await _timetable_courses(identity, str(body.get("semester") or ""))
        grid = _grid_of(courses, str(body.get("semester") or ""))
    except Exception:  # noqa: BLE001
        grid = None

    result = forecast(
        goal_text=params["goal_text"],
        goal_id=params["goal_id"],
        mastery=_mastery_map(),
        weeks_remaining=params["weeks_remaining"],
        hours_per_day=params["hours_per_day"],
        grid=grid,
        # 字段名两套都认：界面写 ``hours_per_week``，内核参数叫
        # ``self_reported_hours_per_week``。此前只认后者 → 界面上填了「每周可学」
        # 却被当成没填，风险预测退回行为数据、结论一路「来不及」（2026-10-26 修）。
        self_reported_hours_per_week=_positive_or_none(
            body.get("self_reported_hours_per_week") or body.get("hours_per_week")
        ),
    )
    return result.to_dict()


def _learning_path_summary(path: Any, hours_per_day: float, days: int) -> str:
    """把日计划压成**一句能读的话**（工作台那一栏是纯文本，不渲染富结构）。

    为什么端点必须给这个字段：前端拿到没有 ``summary`` 的响应会回落成
    ``JSON.stringify``，学生看到的是 ``{"student_id":...}`` 一整屏原始 JSON
    （2026-11-02 实测，工作台「学习路径」按钮）。形状可以不变，
    但"给人看的那一句"不能没有。

    口径说明：这里只陈述**排了什么、没排什么**，不做鼓励式修辞 ——
    ``unscheduled`` 非空必须原样报出来，不能因为"看着不好"就省掉。

    ⚠ 数字必须自洽：早先写死「未来 {days} 天」，于是 ``days=0`` 会输出
    「未来 0 天安排了 2 个知识点」、请求 7 天而只有 6 天装得下时说"7 天"。
    现在按**实际有任务的天数**说，窗口更大时补一句差距。
    """
    tasks = [t for day in (path.daily_plan or []) for t in day]
    if not tasks:
        if path.unscheduled:
            return (
                f"有 {len(path.unscheduled)} 个知识点排不进去（按每天 {hours_per_day:g} 小时算不下），"
                "把每日可用时长调大或增加天数再试"
            )
        return "当前没有待学的知识点：缺口为空，可以转入复习与巩固"

    total_min = sum(int(t.minutes) for t in tasks)
    hours, minutes = divmod(total_min, 60)
    spent = f"{hours} 小时" + (f" {minutes} 分钟" if minutes else "")

    used_days = len([d for d in path.daily_plan if d])
    if used_days < days:
        when = f"{days} 天窗口里只排得下 {used_days} 天，共"
    else:
        when = f"未来 {used_days} 天"

    head = f"{when}安排了 {len(tasks)} 个知识点，合计约 {spent}"

    first = path.daily_plan[0] if path.daily_plan else []
    if first:
        names = "、".join(t.node_name for t in first)
        head += f"。第 1 天：{names}"
    if len(path.daily_plan) > 1:
        second = path.daily_plan[1]
        if second:
            head += f"；第 2 天：{'、'.join(t.node_name for t in second)}"

    # 每日上限低于一节时，实际是"按最小一节排"——不说清就变成静默超排
    period = int(settings.period_minutes)
    if hours_per_day * 60 < period:
        head += (
            f"。注意：每日上限 {hours_per_day:g} 小时不足一节（{period} 分钟），"
            "实际按最少一节排，会略超你的上限"
        )
    if path.unscheduled:
        head += (
            f"。另有 {len(path.unscheduled)} 个没排进去（学时不够），"
            "可以调大每日可用时长或增加天数"
        )
    return head


@app.post("/api/student/learning-path")
async def learning_path(body: dict[str, Any], request: Request):
    _identity(request, str(body.get("username") or ""))
    from src.personalization.learning_path import LearningPathGenerator

    target = str(body.get("target") or body.get("goal") or "").strip()
    from src.knowledge_graph.builder import kg_builder

    node_id = None
    if target:
        node = kg_builder.get_node(target) or kg_builder.find_by_name(target)
        if node is None:
            raise HTTPException(status_code=404, detail=f"知识图谱里没有「{target}」")
        node_id = node.id

    #: 0 与负数一律当「没填」→ 用默认值。否则摘要会写出
    #: 「每日上限 -1 小时不足一节」这种话（实测），比不提示更糟。
    hours_per_day = _positive_or_none(body.get("hours_per_day")) or settings.default_hours_per_day
    #: ``days`` 是"要排几天"，0/负数没有意义 —— 生成器按 0 会当成"不限制"照排，
    #: 于是摘要写出「未来 0 天安排了 2 个知识点」这种自相矛盾的话（实测）。
    #: 下限收在 1，与前端「天数」输入框的 min 一致。
    days = max(1, _as_int(body.get("days"), 7))
    path = LearningPathGenerator(hours_per_day=hours_per_day).generate(
        student_id=_who(),
        mastery=_mastery_map(),
        course_week=_as_int(body.get("course_week"), 1),
        days=days,
        target_node=node_id,
    )
    payload = path.to_dict()
    # 追加而非改造：``days``/``unscheduled`` 的原有形状不动，e2e 与前端都还能用
    payload["ok"] = True
    payload["summary"] = _learning_path_summary(path, hours_per_day, days)
    return payload


# ═══════════════════════════════════════
# 学情分析
# ═══════════════════════════════════════

@app.post("/api/analytics/bias-check")
async def analytics_bias(body: dict[str, Any], request: Request):
    """偏科检测：**学生手输多学科成绩 + 本地统计**（工作台按钮的契约）。

    ⚠️ 与 ``AnalyticsAgent.analyze_subject_bias``（按超星课程知识点强弱，
    需要 course_id 与连接器数据）是**两个入口**，不共用路由 —— 恢复时曾接错，
    导致工作台按钮 400（2026-10-25 实测发现）。
    """
    _guard_quota(request)
    from src.personalization.bias_check import DEFAULT_BIAS_THRESHOLD, bias_stats

    _identity(request, str(body.get("username") or ""))
    scores = body.get("scores")
    threshold = body.get("bias_threshold")
    try:
        return bias_stats(
            scores,
            bias_threshold=float(threshold) if threshold is not None else DEFAULT_BIAS_THRESHOLD,
        )
    except ValueError as exc:
        raise _BadRequest(str(exc)) from None


@app.post("/api/analytics/pace")
async def analytics_pace(body: dict[str, Any], request: Request):
    """节奏检查：本地确定性计算（B4 契约 —— 输出节奏字段，不混入偏科模板）。"""
    _guard_quota(request)
    from src.personalization.bias_check import pace_stats

    _identity(request, str(body.get("username") or ""))
    try:
        return pace_stats(
            body.get("schedule"),
            course_week=int(body.get("course_week") or 0),
            mastery=body.get("mastery") or {},
            activity=body.get("activity") or {},
        )
    except (ValueError, TypeError) as exc:
        raise _BadRequest(str(exc)) from None


# ═══════════════════════════════════════
# 课表（内嵌子系统的只读入口）
# ═══════════════════════════════════════

@app.get("/api/timetable/status")
async def timetable_status():
    from src import timetable_embed

    ready = timetable_embed.is_ready()
    payload: dict[str, Any] = {
        "ok": ready,
        "mount": timetable_embed.MOUNT_PREFIX,
        "ready": ready,
    }
    if not ready:
        payload["detail"] = timetable_embed.setup_error() or "课表子系统未初始化"
        payload["hint"] = timetable_embed.env_boot_hint()
        return payload

    try:
        status, body = await _bridge_async("GET", "ping")
        payload["bridge_status"] = status
        payload["bridge"] = body
    except Exception as exc:  # noqa: BLE001
        payload["ok"] = False
        payload["detail"] = f"课表桥接不可用：{exc}"
    return payload


@app.get("/api/timetable/courses")
async def timetable_courses(request: Request):
    identity = _identity(request, request.query_params.get("username") or "")
    courses = await _timetable_courses(identity, request.query_params.get("semester") or "")
    return {
        "ok": True,
        "username": identity,
        "semester": request.query_params.get("semester") or None,
        "count": len(courses),
        "courses": courses,
    }


@app.get("/api/timetable/grid")
async def timetable_grid(request: Request):
    """课表页取数（frontend/js/timetable.js 的消费契约）。

    契约要点（该 JS 由后端**按周展开**的占用表驱动，本端点不重算解析 ——
    节次/周次解析只在 src/scheduling/slots.py 实现一次）：

    * ``grid.by_week["<周>"]["<星期>-<节>"] = 课程名`` —— 渲染栅格的唯一来源；
    * ``grid.free_by_week["<周>"]["<星期>"] = 空闲节次列表`` —— 表尾「空闲」行；
    * ``courses`` 是**时段**序列（含 effective_weeks），清单的「本周有无课」由此判定；
    * ``is_current_semester=false`` 时前端如实提示「这不是当前学期的课表」。
    """
    identity = _identity(request, request.query_params.get("username") or "")
    semester = request.query_params.get("semester") or ""
    raw_courses = await _timetable_courses(identity, semester)

    from src.scheduling.slots import current_semester, rank_semesters
    from src.scheduling.slots import TimeGrid

    ranked = rank_semesters(raw_courses)
    chosen = semester or next(
        (r["semester"] for r in ranked if r.get("valid")), ""
    )
    weeks = 16
    grid = TimeGrid.from_courses(raw_courses, semester=chosen or "unknown", weeks=weeks)

    # ── 按周展开占用 ──
    by_week: dict[str, dict[str, str]] = {}
    free_by_week: dict[str, dict[str, list[int]]] = {}
    free_counts_by_week: dict[str, int] = {}
    for w in range(1, weeks + 1):
        cells: dict[str, str] = {}
        for occ in grid.courses:
            if w not in occ.effective_weeks:
                continue
            for p in occ.periods:
                cells[f"{occ.week_day}-{p}"] = occ.course_name
        free = {d: grid.free_periods(w, d) for d in range(1, 8)}
        by_week[str(w)] = cells
        free_by_week[str(w)] = free
        free_counts_by_week[str(w)] = sum(len(v) for v in free.values())

    course_rows = [occ.to_dict() for occ in grid.courses]
    now_sem = current_semester()
    unparsed = [
        {**x, "raw_time_slot": x.get("time_slot")} for x in grid.unparsed
    ]

    return {
        "ok": True,
        "username": identity,
        "semester": grid.semester,
        "current_semester": now_sem,
        "is_current_semester": grid.semester == now_sem,
        "semesters": ranked,
        "slot_count": len(grid.courses),
        "course_count": len({occ.course_name for occ in grid.courses}),
        "parity_slot_count": sum(1 for occ in grid.courses if occ.week_parity != "all"),
        "total_slots": grid.total_slots,
        "occupied_slots": grid.occupied_count,
        "occupancy_rate": grid.occupancy_rate,
        "free_counts_by_week": free_counts_by_week,
        "conflicts": grid.conflicts(),
        "data_quality": {
            "unparsed": unparsed,
            "skipped_other_semester": list(grid.skipped_other_semester),
            "clamped": list(grid.clamped),
        },
        "web_url": "/timetable",
        "courses": course_rows,
        "grid": {
            "days": 7,
            "weeks": weeks,
            "periods_per_day": 12,  # 与课表周视图档位一致（1-12 节）
            "by_week": by_week,
            "free_by_week": free_by_week,
        },
    }


# ═══════════════════════════════════════
# 课程对齐 / 关联 / 建课
# ═══════════════════════════════════════

@app.post("/api/courses/align")
async def courses_align(body: dict[str, Any], request: Request):
    """以**课表**为基准，用学习通课程做辅助确认。

    响应形状是**界面与 e2e 共同的契约**（P3-5e 定稿）：
    ``ok`` / ``sections{四段}`` / ``timetable_courses``（含 ``slots`` 与 ``linked``）
    / ``counts`` / ``summary`` / ``chaoxing{ok,source,count,detail}``。
    2026-10-26 发现 ``to_dict()`` 只回了扁平的 ``confirmed``/``fuzzy``/…，
    于是工作台拿不到 ``sections``、拿不到 ``linked``，界面上「课程对齐」整块失效 ——
    这里补齐，语义与算法层一致，不重复计算。
    """
    identity = _identity(request, str(body.get("username") or ""))
    from src.scheduling import course_links
    from src.scheduling.align import align

    semester = str(body.get("semester") or "")
    timetable_rows = await _timetable_courses(identity, semester)

    # ── 基准学期自动选中（P3-5e 契约里写着，此前一直没实现）──────────────
    # 不传学期时桥接会**跨学期**把全部课程一起返回（``semester: null``）。
    # 于是对齐会拿「所有学期的课表」去比学习通，关联查询也按空串查不到任何东西
    # （2026-10-26 实测：界面 5 门课全显示「未关联」，已关联的还会被重新勾上）。
    # 学期选择沿用唯一来源 ``rank_semesters``（课程数优先、新旧次之），
    # 与 ``/api/timetable/grid`` 同一套规则，不另写一份。
    from src.scheduling.slots import normalize_semester, rank_semesters

    if not semester:
        semester = next(
            (r["semester"] for r in rank_semesters(timetable_rows) if r.get("valid")), ""
        )
    if semester:
        timetable_rows = [
            row for row in timetable_rows
            if (normalize_semester(str(row.get("semester") or ""))
                or str(row.get("semester") or "")) == semester
        ]

    chaoxing_rows = body.get("chaoxing_courses")
    source = "client"
    if chaoxing_rows is None:
        # 未提供就自己抓：抓不到**如实报错**，不假装"没有课程"
        from src.agents.platform_agent import PlatformAgent

        source = "live"
        try:
            chaoxing_rows = await PlatformAgent().get_courses()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=503,
                detail=f"学习通课程不可用（{type(exc).__name__}: {exc}）；"
                       "请先绑定学习通账号，或在请求体里直接给 chaoxing_courses",
            ) from exc

    result = align(chaoxing_rows, timetable_rows, semester=semester)
    payload = result.to_dict()

    #: **实际使用的学期**。``semester`` 允许为空（界面就不传），此时 align() 会
    #: 自动选中基准学期并把结果写进 payload。后续一切「按学期查」都必须用它 ——
    #: 用那个空串查关联会得到 0 条，于是已关联的课在界面上全显示成「未关联」，
    #: 而 applyDefaultPicks 又会把它们重新勾上（2026-10-26 实测：界面 5 门全未关联）。
    effective_semester = str(payload.get("semester") or semester or "")

    # 已关联的课表课程（按学期）：界面据此跳过默认勾选，并把「上次关联」显示出来
    try:
        linked_rows = course_links.load(identity, effective_semester).get("links") or []
    except course_links.CourseLinkError:
        linked_rows = []
    linked_by_name = {
        str(x.get("timetable_course_name") or ""): x for x in linked_rows
    }

    sections: dict[str, list[dict[str, Any]]] = {}
    for bucket in ("confirmed", "fuzzy", "unrelated"):
        rows = []
        for item in payload.get(bucket) or []:
            row = dict(item)
            link = linked_by_name.get(str(row.get("matched_name") or ""))
            row["linked"] = bool(link)
            if link:
                row["linked_at"] = link.get("confirmed_at")
            rows.append(row)
        sections[bucket] = rows
    sections["timetable_only"] = payload.get("timetable_only") or []

    # 课表课程目录：**按课程名归并**，一个课程一项、时段收进 slots
    # （本周视图里同名课可能有多个时段，界面要的是一行一门课）
    grouped: dict[str, dict[str, Any]] = {}
    for row in timetable_rows:
        name = str(row.get("course_name") or "").strip()
        if not name:
            continue
        item = grouped.setdefault(
            name,
            {"course_name": name, "teacher": row.get("teacher") or "",
             "semester": row.get("semester") or effective_semester, "slots": []},
        )
        slot = f"周{'一二三四五六日'[int(row['week_day']) - 1]} {row.get('time_slot') or ''}".strip() \
            if row.get("week_day") and 1 <= int(row["week_day"]) <= 7 else ""
        if slot and slot not in item["slots"]:
            item["slots"].append(slot)

    return {
        "ok": True,
        "semester": effective_semester,
        "counts": payload.get("counts") or {},
        "summary": payload.get("summary") or "",
        "sections": sections,
        # 扁平键保留：已有调用方（冒烟脚本 / 脚本化断言）直接读它们
        "confirmed": payload.get("confirmed") or [],
        "fuzzy": payload.get("fuzzy") or [],
        "unrelated": payload.get("unrelated") or [],
        "timetable_only": sections["timetable_only"],
        "timetable_courses": list(grouped.values()),
        "timetable_course_count": len(grouped),
        # 学习通来源如实上报：client=调用方给定，live=本次真抓
        "chaoxing": {
            "ok": True,
            "source": source,
            "count": len(chaoxing_rows or []),
            "detail": "",
        },
    }


@app.get("/api/courses/links")
async def courses_links_get(request: Request):
    from src.scheduling import course_links

    identity = _identity(request, request.query_params.get("username") or "")
    semester = request.query_params.get("semester") or ""
    try:
        return course_links.load(identity, semester)
    except course_links.CourseLinkError as exc:
        raise _CodedError("link_store_error", str(exc)) from exc


@app.post("/api/courses/links")
async def courses_links_save(body: dict[str, Any], request: Request):
    """确认后写入课程关联。

    语义是**并入**（按课表课程名同名校准覆盖），不是整学期替换：
    界面上「绑定这门课」一次只提交一两门，若用 ``save`` 整表覆盖，
    之前已确认的关联会被这一批冲掉（2026-10-26 修；``upsert`` 本身幂等，
    同一批提交两次不会产生重复条目）。
    """
    from src.scheduling import course_links

    identity = _identity(request, str(body.get("username") or ""))
    if not body.get("confirmed"):
        raise _CodedError("not_confirmed", "需要 confirmed=true 才写入关联（关联会改动你的课表数据）")
    semester = str(_need(body, "semester")).strip()
    links = body.get("links")
    if not isinstance(links, list) or not links:
        raise _CodedError("empty_links", "links 必须是非空数组")
    for item in links:
        if not isinstance(item, dict) or not str(
            item.get("timetable_course_name") or ""
        ).strip():
            raise _CodedError("bad_link", "每条关联都必须带 timetable_course_name（课表里的课程名）")
    try:
        return course_links.upsert(identity, semester, links)
    except course_links.CourseLinkError as exc:
        raise _CodedError("link_store_error", str(exc)) from exc


@app.post("/api/courses/links/remove")
async def courses_links_remove(body: dict[str, Any], request: Request):
    from src.scheduling import course_links

    identity = _identity(request, str(body.get("username") or ""))
    semester = str(_need(body, "semester")).strip()
    # 三个键都收：界面用 names，e2e 脚本与早期调用方用 course_names / 单条 name。
    # 只认一个键会让另一边静默 400（本轮真踩过：脚本清理失败 → 关联残留）。
    names = body.get("names") or body.get("course_names") or (
        [body["name"]] if body.get("name") else [])
    if not names:
        raise _CodedError("empty_names", "缺少字段 names（要取消关联的课表课程名）")
    try:
        return course_links.drop(identity, semester, names)
    except course_links.CourseLinkError as exc:
        raise _CodedError("link_store_error", str(exc)) from exc


@app.post("/api/courses/create")
async def courses_create(body: dict[str, Any], request: Request):
    """一键建课：把学习通课程加成课表里的空白课程卡（不编造上课时段）。"""
    identity = _identity(request, str(body.get("username") or ""))
    if not body.get("confirmed"):
        raise _CodedError("not_confirmed", "需要 confirmed=true 才建课（会改动你的课表数据）")

    semester = str(_need(body, "semester")).strip()
    courses = body.get("courses")
    if not isinstance(courses, list) or not courses:
        raise _CodedError("empty_courses", "courses 必须是非空数组")

    status, payload = await _bridge_async(
        "POST",
        # 真实路由是 ``/agent-bridge/create/``；曾写成 "courses/create" →
        # 恒 404（一键建课整条链路是死的，2026-10-26 修）
        "create",
        body={"username": identity, "semester": semester, "courses": courses},
    )
    if status != 200:
        raise _bridge_error(status, payload)

    # 摘要由智能体侧拼：课表桥接只回结构化计数，「怎么说人话」是这一层的事
    created = int(payload.get("created_courses") or 0)
    reused = int(payload.get("reused_courses") or 0)
    errors = payload.get("errors") or []
    bits: list[str] = []
    if created:
        bits.append(f"新建 {created} 门课程卡")
    if reused:
        bits.append(f"复用已有 {reused} 门")
    summary = "、".join(bits) or "没有可建的课程"
    if created:
        summary += "；这批课暂时没有上课时间，已放进「待排课」，补上星期与节次后会回到周视图"
    if errors:
        first = errors[0] if isinstance(errors[0], str) else str(errors[0])
        summary += f"；另有 {len(errors)} 门未建成（{first}）"
    return {"ok": True, "summary": summary, **payload}


# ═══════════════════════════════════════
# Agent Bus 演示（多 Agent 协商）
# ═══════════════════════════════════════

class DemoBody(BaseModel):
    course_id: str = "CS101"


def _msg_dict(msg: Any) -> dict[str, Any]:
    """AgentMessage → 可 JSON 化的 dict（含前端消费的 timestamp）。"""
    if hasattr(msg, "to_dict"):
        row = msg.to_dict()
    elif hasattr(msg, "__dataclass_fields__"):
        from dataclasses import asdict

        row = asdict(msg)
    else:
        row = dict(msg)
    row["type"] = getattr(row.get("type"), "value", row.get("type"))
    row.setdefault("timestamp", row.get("created_at") or "")
    return row


class _DemoConnector:
    """演示用连接器：零浏览器、零网络，产出**形状与真实连接器一致**的数据。

    签名必须与真实连接器对齐（``course_id, clazz_id, cpi``）——
    ``PlatformAgent._build_kwargs`` 是按方法名统一下发这三个关键字的，
    少一个就会在协商链里抛 ``TypeError``（缺陷 B1 的根因）。
    """

    #: 知识点得分（偏科演示要有梯度，才能看出薄弱与优势）
    #: 得分制 0~100（AnalyticsAgent 的判定阈值是 60 / 85）
    _TOPICS: dict[str, float] = {
        "二叉树": 42.0,
        "图": 51.0,
        "动态规划": 38.0,
        "排序": 74.0,
        "哈希表": 88.0,
    }

    async def get_courses(self) -> list[dict]:
        return [{"course_id": "CS101", "course_name": "数据结构与算法", "course_id_code": "CS101"}]

    async def get_chapter_tree(
        self, course_id: str, clazz_id: str | None = None, cpi: str | None = None
    ) -> list[dict]:
        return [
            {"chapter_id": f"{course_id}-ch{i}", "name": name, "progress": round(score / 100, 2)}
            for i, (name, score) in enumerate(self._TOPICS.items(), start=1)
        ]

    async def get_assignment_stats(
        self, course_id: str, clazz_id: str | None = None, cpi: str | None = None
    ) -> dict:
        return {
            "course_id": course_id,
            "clazz_id": clazz_id or "",
            "cpi": cpi or "",
            "total": len(self._TOPICS) * 4,
            "submitted": sum(2 + int(s / 25) for s in self._TOPICS.values()),
            "topic_scores": dict(self._TOPICS),
        }

    async def get_student_list(
        self, course_id: str, clazz_id: str | None = None, cpi: str | None = None
    ) -> list[dict]:
        return [
            {
                "student_id": f"S{index:03d}",
                "name": f"演示学生{index}",
                "course_id": course_id,
                "progress": round(0.3 + 0.12 * (index - 1), 2),
                "score": round(55 + 7 * (index - 1), 1),
            }
            for index in range(1, 6)
        ]

    async def get_discussion_data(
        self, course_id: str, clazz_id: str | None = None, cpi: str | None = None
    ) -> list[dict]:
        return [
            {"topic": name, "replies": 3 + index, "unanswered": index % 2}
            for index, name in enumerate(self._TOPICS, start=1)
        ]

    async def get_my_assignments(
        self, course_id: str, clazz_id: str | None = None, cpi: str | None = None
    ) -> list[dict]:
        return [
            {"assignment_id": f"{course_id}-a1", "title": "第 3 章作业", "status": "pending"}
        ]


@app.post("/api/agent-bus/demo-negotiation")
async def demo_negotiation(body: DemoBody, request: Request):
    """跑一次真实的多 Agent 协商（Analytics 经 Bus 向 Platform 取数 → 析偏科）。

    连接器换成 :class:`_DemoConnector`，其余链路（Bus 协商、能力路由、
    结果封装）全部走真实实现 —— 演示失败就等于真链路失败。
    """
    _guard_quota(request)
    from src.agents.analytics_agent import AnalyticsAgent
    from src.agents.platform_agent import PlatformAgent
    from src.harness.agent_bus import AgentBus

    course_id = (body.course_id or "CS101").strip() or "CS101"
    bus = AgentBus()

    platform = PlatformAgent(connector=_DemoConnector())
    analytics = AnalyticsAgent(bus=bus)

    # 把 Platform 的读能力登记到 Bus 上（真实链路：Analytics 经 Bus 请求）
    for cap in ("get_assignment_stats", "get_student_list", "get_chapter_tree"):
        async def _handler(payload: dict, _cap=cap) -> Any:
            fn = getattr(platform, _cap)
            return await fn(
                payload.get("course_id") or course_id,
                clazz_id=payload.get("clazz_id"),
                cpi=payload.get("cpi"),
            )

        bus.register_capability("platform_agent", cap, _handler)

    result = await analytics.analyze_subject_bias(course_id=course_id)

    history = [_msg_dict(m) for m in bus.history]
    return {
        "course_id": course_id,
        "history": history,
        "result": result,
    }


@app.get("/api/agent-bus/history")
async def agent_bus_history():
    """协商消息历史（Bus 为空时返回空列表，不伪造）."""
    from src.harness.agent_bus import agent_bus

    messages = []
    for msg in agent_bus.history:
        messages.append(_msg_dict(msg))
    return {
        "count": len(messages),
        "capabilities": agent_bus.capabilities(),
        "messages": messages,
    }


# ═══════════════════════════════════════
# 启动钩子
# ═══════════════════════════════════════

@app.on_event("startup")
async def _on_startup() -> None:
    logger.info(
        f"教学智能体启动：{settings.host}:{settings.port} "
        f"（DEBUG={settings.debug}，课表挂载 {__import__('src.timetable_embed', fromlist=['MOUNT_PREFIX']).MOUNT_PREFIX}）"
    )

    # 向量索引自愈：换了嵌入模型（维度会变）或库是空的，这里就把索引重建好。
    # 为什么放在启动：`ensure_index()` 只在「模型签名不一致」或「库为空」时才真正干活，
    # 平时就是一次 count()，代价可忽略；而如果不做，换模型后第一次检索会撞空库，
    # 表现为「RAG 突然什么都搜不到」，比慢 200ms 难查得多。
    # 任何失败都不该拦住服务启动 —— 检索是增强能力，不是生存前提。
    try:
        from src.rag.store import vector_store

        report = vector_store.ensure_index()
        logger.info(
            f"向量索引：{report['backend']}（{report['dimension']} 维，"
            f"语义={report['semantic']}）{report['action']} / {report['documents']} 条"
        )
        for line in report.get("trail", [])[1:]:
            logger.info(f"  · {line}")
    except Exception as exc:  # noqa: BLE001 - 索引不可用不该让整个服务起不来
        logger.warning(f"向量索引初始化失败（检索将降级/为空）：{type(exc).__name__}: {exc}")


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    from src.llm.client import llm_client

    await llm_client.aclose()


# ═══════════════════════════════════════
# 课表内嵌挂载（P2 一体化）
# ═══════════════════════════════════════
from src import timetable_embed  # noqa: E402  （挂载必须在路由全部注册之后，见下）

# 顺序是刻意的（见 src/timetable_embed.py 模块文档）：
#   ① /timetable/static、/timetable/media 两个 StaticFiles 先注册，
#      否则会被下面的兜底 Mount 吃掉；
#   ② 整个挂载段必须在**所有显式路由之后** —— /timetable 精确路径
#      归智能体自己的课表页（上面的 timetable_page），子路径才归 Django。
# 匿名访问由门控（SessionGateMiddleware）先挡：/timetable 在 PROTECTED_PAGES。

for _mount_path, _mount_dir in timetable_embed.static_mounts():  # noqa: E402
    app.mount(
        _mount_path,
        StaticFiles(directory=str(_mount_dir), check_dir=False),
        name=_mount_path,
    )
app.mount(  # noqa: E402
    timetable_embed.MOUNT_PREFIX,
    timetable_embed.TimetableSubApp(),
    name="timetable_subapp",
)
