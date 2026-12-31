"""免密票据（SSO）—— 签发与消费都只在这一份实现里。

## 分工纪律

签名算法、TTL、一次性消费**只在这里**；智能体侧（``src/timetable_embed.py``、
``src/connectors/timetable.py``）只调用、只透传，**不复制任何签名逻辑** ——
两端各写一份 HMAC 迟早漂移（这条纪律从 2026-09-18 统一登录起生效）。

## 票据形态

``issue_ticket(username)`` 返回 ``(ticket, ttl)``。ticket 是
``username:expires_at:nonce:hmac`` 的点分串，HMAC-SHA256 以 ``SESSION_SECRET``
（缺省时自动生成并落盘 ``.sso_secret``）为密钥。

* **一次性**：消费过的 nonce 进内存集合，重放直接拒绝；
* **短时效**：默认 60 秒 —— 免密登录只该发生在"刚点进去"的一瞬；
* **不落库**：票据不进数据库，泄露面只有响应体那一瞬。

## 端点

* ``POST /agent-bridge/verify/``      —— 凭据校验（用 Django ``authenticate``，
  与课表 ``/login/`` 页同一套策略），返回 200 + ``ok`` 布尔，**不抛 401**；
* ``POST /agent-bridge/sso-ticket/``  —— 换一次性免密登录链接；
* ``GET  /sso/?ticket=...&next=...``  —— 消费票据，写会话后重定向。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time

from django.contrib.auth import authenticate, login as auth_login
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .auth import require_token

TICKET_TTL_SECONDS = 60

_secret_path = os.path.join(os.path.dirname(__file__), ".sso_secret")
_used_nonces: set[str] = set()


def _secret() -> str:
    """签名密钥：优先环境变量；独立运行时自动生成并落盘（0600 语义由文件系统保证有限）。"""
    env = (os.environ.get("SESSION_SECRET") or "").strip()
    if env:
        return env
    if os.path.exists(_secret_path):
        with open(_secret_path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    generated = secrets.token_hex(32)
    with open(_secret_path, "w", encoding="utf-8") as fh:
        fh.write(generated)
    return generated


def _sign(payload: str) -> str:
    return hmac.new(_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()


def issue_ticket(username: str, next_path: str = "/schedule/") -> tuple[str, int]:
    """签发一次性票据 → ``(ticket, ttl_seconds)``。"""
    username = (username or "").strip()
    if not username:
        raise ValueError("username 不能为空")
    expires = int(time.time()) + TICKET_TTL_SECONDS
    nonce = secrets.token_hex(8)
    payload = f"{username}:{expires}:{nonce}"
    return f"{payload}:{_sign(payload)}", TICKET_TTL_SECONDS


def consume_ticket(ticket: str) -> tuple[str | None, str, str]:
    """校验并消费票据。

    Returns:
        ``(username, next_path, error_code)``；成功时 ``error_code`` 为空串。
        无论成败，nonce 都会被消费（失败重试必须换新票据）。
    """
    try:
        username, expires, nonce, sig = (ticket or "").split(":", 3)
    except ValueError:
        return None, "/", "malformed"

    if nonce in _used_nonces:
        return None, "/", "replayed"
    _used_nonces.add(nonce)
    if len(_used_nonces) > 4096:  # 防集合无限增长：进程内票据本就短命
        _used_nonces.clear()

    payload = f"{username}:{expires}:{nonce}"
    if not hmac.compare_digest(_sign(payload), sig):
        return None, "/", "bad_signature"
    if int(expires) < time.time():
        return None, "/", "expired"
    if not username:
        return None, "/", "malformed"
    return username, "/", ""


def _body(request) -> dict:
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


@csrf_exempt
@require_http_methods(["POST"])
@require_token
def verify(request):
    """凭据校验：200 + ok 布尔（凭据错误不是 HTTP 错误）。"""
    data = _body(request)
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")

    user = authenticate(request, username=username, password=password)
    if user is None or not user.is_active:
        return JsonResponse({
            "ok": False,
            "reason": "bad_credentials",
            "detail": "账号或密码错误",
            "username": username,
        })
    profile = getattr(user, "syh_profile", None)
    return JsonResponse({
        "ok": True,
        "username": user.username,
        "nickname": getattr(profile, "nickname", "") or user.username,
        "role": getattr(profile, "role", "") or "student",
    })


@csrf_exempt
@require_http_methods(["POST"])
@require_token
def sso_ticket(request):
    """用 Token 换一张**学生**的免密登录链接（智能体已先校验过会话身份）。"""
    data = _body(request)
    username = str(data.get("username") or "").strip()
    next_path = str(data.get("next") or "/schedule/")

    from django.contrib.auth.models import User

    user = User.objects.filter(username=username, is_active=True).first()
    if user is None:
        return JsonResponse(
            {"ok": False, "reason": "user_not_found", "detail": f"用户不存在：{username!r}"},
            status=404,
        )

    ticket, ttl = issue_ticket(user.username, next_path)
    # 相对路径：内嵌模式由挂载层补 /timetable 前缀，独立运行时就是同源根路径
    login_url = f"{reverse('sso_consume')}?ticket={ticket}&next={next_path}"
    return JsonResponse({"ok": True, "login_url": login_url, "ttl": ttl, "username": username})


def sso_consume(request):
    """消费票据：写 Django 会话后跳 ``next``。失败落在登录页并带原因码。"""
    ticket = request.GET.get("ticket") or ""
    next_path = request.GET.get("next") or "/schedule/"
    if not next_path.startswith("/"):  # 只允许站内跳转
        next_path = "/schedule/"

    username, _next, error = consume_ticket(ticket)
    if error:
        return HttpResponseRedirect(
            f"/login/?sso_error={error}&next={next_path}"
        )

    from django.contrib.auth.models import User

    user = User.objects.filter(username=username, is_active=True).first()
    if user is None:
        return HttpResponseRedirect(f"/login/?sso_error=user_not_found&next={next_path}")

    auth_login(request, user)
    return HttpResponseRedirect(next_path)
