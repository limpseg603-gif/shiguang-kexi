"""把拾光课表（Django）作为**子系统**嵌进智能体进程（P2 一体化重构）。

## 为什么是"进程内嵌"而不是"反向代理"

反代（口径 A）只是把两个进程伪装成一个域名，登录仍是两套、部署仍是两个端口。
进程内嵌（口径 B）才是真正的"课表是智能体的一部分"：一个进程、一个端口、
一套会话；课表不再对外暴露，也不再需要自己的身份源。

## 挂载形态

```
/                     智能体首页
/login  /console  ...  智能体页面
/api/...               智能体 API
/timetable/static/...  ← 课表的静态资源（Starlette StaticFiles）
/timetable/media/...   ← 课表的媒体文件
/timetable/...         ← 课表本身
```

顺序很重要：两个 StaticFiles 必须**先注册**，否则会被后面的兜底挂载吃掉；
且整个挂载要在**所有显式路由之后**（`/timetable` 精确路径归智能体的入口路由）。

## HTTP 走 WSGI、WebSocket 走 ASGI —— 这是一处被实测逼出来的取舍

最初直接挂 Django 的 **ASGI** 应用（想连 Channels 的 WebSocket 一起拿），
结果一路撞到：

    django.core.exceptions.RequestAborted  ← asgi.py: listen_for_disconnect

根因是 **Django 的 ASGI handler 与 Starlette 的 ``BaseHTTPMiddleware`` 抢 receive 通道**：
本项目的会话门控 ``SessionGateMiddleware`` 正是 ``BaseHTTPMiddleware``，
它在响应结束后会给内层应用发 ``http.disconnect``，而 Django 的
``listen_for_disconnect`` 收到后抛 ``RequestAborted``，此时响应还没写完 →
客户端看到 "Server disconnected without sending a response"。

**处理**：
* **HTTP → WSGI**（``a2wsgi.WSGIMiddleware``）。WSGI 没有 receive 通道，
  这一整类竞态从根上不存在。
* **WebSocket → 仍走 Django 的 ASGI 应用**。``BaseHTTPMiddleware`` 只管 HTTP，
  不碰 websocket scope，所以课表的 Channels 聊天室照常可用。

## URL 前缀由谁负责

* 挂载层：Starlette 的 ``Mount`` 会把 ``/timetable`` 从 ``scope["path"]`` 剥掉，
  并写进 ``scope["root_path"]``；
* Django / a2wsgi：从 ``root_path`` 得到 script prefix，于是 ``{% url %}`` /
  ``reverse()`` 自动带上 ``/timetable``。

**只有这一处管前缀**（外加 ``settings_embed`` 里的 STATIC/MEDIA URL）。

## 惰性初始化 + 可读降级

Django 只装在"合并后的运行环境"里。若当前解释器没有 Django，**不能**让整个
智能体起不来，也**不能**静默装作课表存在。做法：挂载点永远在，首次请求时尝试
初始化；失败则返回一页说明（含具体原因）并写 ERROR 日志。

## 进程内签发票据

独立运行时，智能体与课表之间靠 HTTP + ``X-Agent-Token`` 通信。嵌入之后再用 HTTP
就是自己请求自己 —— 既慢又平白多一层失败面（实测还会撞上 daphne 的 keep-alive
复用问题）。所以免密票据改为**进程内直接调** ``agent_bridge.sso``。
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from urllib.parse import urlencode

from loguru import logger

from src.config import settings

#: 挂载前缀 —— 必须与 `schedule_system/settings_embed.py` 的 `_PATH_PREFIX` 一致
MOUNT_PREFIX = "/timetable"

#: 课程表项目目录名（仓库根之下）
#:
#: 嵌入模式使用合并后的依赖环境（依赖见仓库根 requirements.txt）。
_TIMETABLE_DIRNAME = "timetable_system"

_setup_lock = threading.Lock()
_setup_error: str = ""
_http_app = None
_ws_app = None
_sso_module = None


def timetable_root() -> Path:
    return settings.project_root / _TIMETABLE_DIRNAME


def env_boot_hint() -> str:
    """可读降级页用的一句话。"""
    return (
        "课表子系统未启用。请在**合并环境**中运行智能体"
        "（需同时具备 FastAPI 与 Django/channels/daphne）；"
        "详见 docs/一体化重构规划_v1.md。"
    )


def _do_setup() -> None:
    """（幂等、线程安全）完成 django.setup() 并备好 HTTP/WS 两个内层应用。"""
    global _setup_error, _http_app, _ws_app, _sso_module

    if _http_app is not None or _setup_error:
        return
    with _setup_lock:
        if _http_app is not None or _setup_error:
            return
        try:
            root = timetable_root()
            if not (root / "manage.py").exists():
                raise RuntimeError(f"找不到课表项目目录：{root}")

            # ⚠️ 必须在 import django 之前设：asgi.py / wsgi.py 用的都是 setdefault，
            #    先设的赢 —— 这正是"嵌入模式用另一份 settings"的落点。
            os.environ.setdefault(
                "DJANGO_SETTINGS_MODULE", "schedule_system.settings_embed"
            )
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))

            import django  # noqa: PLC0415

            django.setup()

            from a2wsgi import WSGIMiddleware  # noqa: PLC0415

            from schedule_system.asgi import application as asgi_app  # noqa: PLC0415
            from schedule_system.wsgi import application as wsgi_app  # noqa: PLC0415

            from agent_bridge import sso as sso_mod  # noqa: PLC0415

            _http_app = WSGIMiddleware(wsgi_app)
            _ws_app = asgi_app
            _sso_module = sso_mod
            logger.info(f"课表子系统已嵌入：{MOUNT_PREFIX}/ （{root}）")
        except Exception as exc:  # noqa: BLE001 —— 任何初始化失败都要如实报出
            _setup_error = f"{type(exc).__name__}: {exc}"
            logger.error(f"课表子系统初始化失败：{_setup_error}")


def is_ready() -> bool:
    _do_setup()
    return _http_app is not None


def setup_error() -> str:
    _do_setup()
    return _setup_error


def static_mounts() -> list[tuple[str, Path]]:
    """挂载点 → 目录（供主应用注册 StaticFiles）。"""
    root = timetable_root()
    return [
        (f"{MOUNT_PREFIX}/static", root / "static"),
        (f"{MOUNT_PREFIX}/media", root / "media"),
    ]


def issue_sso_location(username: str, next_path: str = f"{MOUNT_PREFIX}/schedule/") -> str:
    """进程内签发免密票据 → 返回**同源相对**跳转地址。

    不走 HTTP：嵌入之后"自己请求自己"没有意义，且会多一层失败面。
    票据的签发与消费都在课表侧（``agent_bridge.sso``），这里只是调用方 ——
    **不复制任何签名逻辑**（那条纪律没变）。
    """
    _do_setup()
    if _sso_module is None:
        raise RuntimeError(f"课表子系统不可用：{_setup_error}")
    ticket, _ttl = _sso_module.issue_ticket(username)
    return f"{MOUNT_PREFIX}/sso/?" + urlencode({"ticket": ticket, "next": next_path})


def call_bridge(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    token: str = "",
) -> tuple[int, dict]:
    """**进程内**调用 ``/agent-bridge/*`` 视图 → ``(status_code, payload)``。

    为什么不用 HTTP：内嵌之后智能体与课表在**同一个进程**里，
    HTTP 往返既慢又会撞上"服务地址从哪来"的老问题 —— 部署时 8080 根本不存在，
    于是 ``fetch_view`` 一律失败，学习方案的「落进真实课表空闲格」直接失效
    （P2 只把 SSO 票据改成了进程内，数据桥漏了这一段，2026-10-14 实测发现）。

    走 :class:`django.test.Client` 而不是直接调视图函数：URLconf、中间件、
    装饰器（``@require_token``）都会被真正执行一遍，**不绕过任何一层**。
    自己拼 ``HttpRequest`` 看着更快，但那等于把桥接的鉴权链在测试路径上旁路掉。

    同步函数：调用方用 ``asyncio.to_thread`` 包一层，别在事件循环里阻塞。
    """
    _do_setup()
    if _http_app is None:
        raise RuntimeError(f"课表子系统不可用：{_setup_error or '未初始化'}")

    import json  # noqa: PLC0415

    from django.test import Client  # noqa: PLC0415

    client = Client(
        headers={"X-Agent-Token": token or ""},
        raise_request_exception=False,  # 让 500 以状态码返回，交给调用方转译
    )
    url = f"/agent-bridge/{path.lstrip('/')}"
    # 桥接路由全部以 ``/`` 结尾；调用方漏写尾斜杠时 Django 的 APPEND_SLASH 会回 301
    # （2026-10-25 实测：/api/timetable/status 传 "ping" 被转 301 → bad_response）。
    # 在这个单点补齐，调用方写不写斜杠行为一致。
    if not url.endswith("/"):
        url += "/"

    if method.upper() == "GET":
        resp = client.get(url, data=params or {})
    else:
        resp = client.post(
            url, data=json.dumps(json_body or {}), content_type="application/json"
        )

    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 —— 非 JSON 也要给出可读原因，而不是抛解析栈
        payload = {
            "error": "bad_response",
            "detail": f"课表子系统返回了非 JSON 内容（HTTP {resp.status_code}）",
        }
    return resp.status_code, payload


_ERROR_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>课表子系统未启用</title>
<style>
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
         background:#FDFCF9; color:#1B133C; }}
  .box {{ max-width:34rem; padding:2rem; background:#fff; border:1px solid #E5E1D8;
          border-radius:12px; }}
  h1 {{ font-size:1.05rem; margin:0 0 .7rem; }}
  p {{ margin:0 0 .6rem; font-size:.9rem; color:#4B5563; line-height:1.8; }}
  code {{ background:#F4F2EC; padding:.1rem .35rem; border-radius:4px; font-size:.85rem; }}
</style></head>
<body><div class="box">
  <h1>课表子系统未启用</h1>
  <p>{hint}</p>
  <p>具体原因：<code>{error}</code></p>
</div></body></html>"""


class TimetableSubApp:
    """挂在 ``/timetable`` 下的子应用。

    * ``http`` → WSGI 桥（见模块 docstring 的取舍说明）
    * ``websocket`` → Django ASGI 应用（Channels 聊天室）

    首次请求才初始化 Django；初始化失败返回**可读说明页**（不是 500、也不是
    静默 404）—— 故障要说人话，这是本项目的既有口径。
    """

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return

        _do_setup()
        if _http_app is None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1011})
                return
            await self._send_error(scope, send)
            return

        if scope["type"] == "http":
            await _http_app(scope, receive, send)
        else:
            await _ws_app(scope, receive, send)

    @staticmethod
    async def _send_error(scope, send) -> None:
        body = _ERROR_HTML.format(hint=env_boot_hint(), error=_setup_error).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})
