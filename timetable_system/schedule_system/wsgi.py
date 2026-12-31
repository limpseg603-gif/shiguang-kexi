"""WSGI 入口 —— **内嵌模式下 HTTP 走的是这一份**。

为什么不是 ASGI：智能体的会话门控是 Starlette 的 ``BaseHTTPMiddleware``，
它会在响应结束后向内层应用发 ``http.disconnect``；Django 的 ASGI handler 收到后
抛 ``RequestAborted``，此时响应还没写完 → 浏览器看到 "Server disconnected"。
WSGI 没有 receive 通道，这一整类竞态从根上不存在（详见 ``src/timetable_embed.py``）。
WebSocket 仍走 ASGI（Channels）。
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "schedule_system.settings")

application = get_wsgi_application()
