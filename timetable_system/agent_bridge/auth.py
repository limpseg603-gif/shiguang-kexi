"""桥接鉴权 —— ``X-Agent-Token`` 单一凭据。

Token 来源（按序取第一个非空值）：

1. 环境变量 ``AGENT_BRIDGE_TOKEN``（内嵌模式：``src/config.py`` 已把 ``.env``
   载入 ``os.environ``，两边自然一致 —— 这是 MEMORY 第 15 条的坑）；
2. ``agent_bridge/.token`` 文件（独立运行时的本地配置）。

两者都缺 → **503 bridge_disabled**（服务存在但没配好，不是 401）；
配了但对不上 → **401 unauthorized**。语义分开，排查时才不用猜。
"""

from __future__ import annotations

import os
from functools import wraps
from pathlib import Path

from django.http import JsonResponse

_TOKEN_FILE = Path(__file__).resolve().parent / ".token"


def expected_token() -> str:
    """当前生效的桥接 Token；未配置返回空串。"""
    env = (os.environ.get("AGENT_BRIDGE_TOKEN") or "").strip()
    if env:
        return env
    try:
        return _TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def require_token(view):
    """视图装饰器：先鉴权，后执行。"""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        expected = expected_token()
        if not expected:
            return JsonResponse(
                {
                    "error": "bridge_disabled",
                    "detail": "桥接未配置 Token（设 AGENT_BRIDGE_TOKEN 或 agent_bridge/.token）",
                },
                status=503,
            )
        got = (request.headers.get("X-Agent-Token") or "").strip()
        if got != expected:
            return JsonResponse(
                {
                    "error": "unauthorized",
                    "detail": "缺少或错误的 X-Agent-Token",
                },
                status=401,
            )
        return view(request, *args, **kwargs)

    return wrapper
