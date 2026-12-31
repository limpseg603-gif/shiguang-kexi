"""智能体会话 —— HMAC 签名 cookie（纯 stdlib，不新增依赖）

## 为什么不装 SessionMiddleware

FastAPI/Starlette 的 ``SessionMiddleware`` 依赖 ``itsdangerous``，本项目当前没装；
而这里需要的只是「把用户名放进一个防篡改的 cookie」，用 ``hmac`` + ``hashlib`` 十几行即可，
不必为它引一个包 —— 与项目「离线可跑、依赖最小」的取向一致。

## 密钥

优先用 ``SESSION_SECRET``；未配置时从 ``AGENT_BRIDGE_TOKEN`` 派生
（那个 Token 两侧本来就必须一致配置，派生后不同用途用不同密钥）。
**两者都没有时拒绝建立会话** —— 不用空密钥签名，那等于没有签名。

## cookie 内容

``base64url(payload).base64url(HMAC-SHA256)``，payload 为
``{"u": 用户名, "n": 昵称, "r": 角色, "iat": 签发时间, "exp": 过期时间}``。
**不含密码、不含任何课表侧凭据** —— 与「不存密码、只存加密会话」的既定策略一致。

## 与 SSO 的分工

本模块只解决「智能体自己认得这位学生」。真正打开课表系统时，另由课表侧
签发一次性短期票据（见 ``agent_bridge/sso.py``）—— 两段各管一段，密钥与用途都不混用。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Optional

from src.config import settings

COOKIE_NAME = "kexi_session"

#: 密钥派生标签：换标签即让所有既有会话失效
_KEY_LABEL = b"kexi-session-v1"


class SessionUnavailable(RuntimeError):
    """无法建立会话（通常是没配置签名密钥）"""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def signing_key() -> bytes:
    """会话签名密钥；未配置任何可用密钥时抛 SessionUnavailable"""
    explicit = (settings.session_secret or "").strip()
    if explicit:
        return hmac.new(explicit.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()

    bridge = (settings.agent_bridge_token or "").strip()
    if bridge:
        return hmac.new(bridge.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()

    raise SessionUnavailable(
        "未配置 SESSION_SECRET，且 AGENT_BRIDGE_TOKEN 也为空，无法签名会话。"
        "请在 .env 里配置其中之一。"
    )


def issue(username: str, nickname: str = "", role: str = "", ttl: Optional[int] = None) -> str:
    """签发会话 cookie 值"""
    now = int(time.time())
    payload = {
        "u": username,
        "n": nickname or username,
        "r": role or "",
        "iat": now,
        "exp": now + int(ttl if ttl is not None else settings.session_ttl),
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = _b64e(hmac.new(signing_key(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def parse(token: Optional[str]) -> Optional[dict[str, Any]]:
    """校验会话 cookie → payload；无效或过期返回 None

    会话无效**不抛异常**：它是每个请求都会走的路径，调用方只关心「有没有登录」。
    """
    if not token or "." not in token:
        return None
    body, _, sig = token.partition(".")
    try:
        expected = _b64e(hmac.new(signing_key(), body.encode("ascii"), hashlib.sha256).digest())
    except SessionUnavailable:
        return None
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64d(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if int(payload.get("exp") or 0) < time.time():
        return None
    return payload if payload.get("u") else None


def set_cookie(response, token: str, max_age: Optional[int] = None) -> None:
    """把会话写进 cookie。

    ``httponly=True`` —— 前端脚本读不到它，降低 XSS 下的会话窃取风险；
    ``samesite="lax"`` 允许从智能体外链跳进课表系统时带上会话；
    ``secure`` 跟随 ``SESSION_COOKIE_SECURE`` —— 公网必须 true，本地 http 必须 false
    （写死任一侧都会在另一种环境下坏掉：false 上线等于明文传输，true 本地登录不上）。
    """
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=int(max_age if max_age is not None else settings.session_ttl),
        httponly=True,
        samesite="lax",
        secure=bool(settings.session_cookie_secure),
        path="/",
    )


def clear_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")
