"""请求级「当前是谁」—— 用 ``contextvars`` 传递，不靠参数层层透传。

## 为什么需要它

P3 之后，学习通凭据是**按账户**取用的：同一个进程要服务多个学生，谁在请求里，
就得用谁的凭据与会话。把 ``account`` 一路加进所有函数签名是最直白的做法，
但代价很大：总线能力（``AgentBus`` 的 handler）、Harness 步骤、连接器工厂……
全都要跟着改签名，而且**任何一处漏传就会退化成"用别人的凭据"** ——
这类错误不会报错，只会静默地把 A 的数据给 B 看。

``contextvars`` 解决的就是这个：入口处设一次，链路上任何地方按需读取，
且**天然按任务隔离**（asyncio 任务会复制上下文，不会串台）。

## 边界（重要）

这里只放"当前账户名"这一个**已经从会话验签过的**事实，不放凭据、不放权限。
取值一律来自 :mod:`src.api.guard` 的会话解析结果 —— 它是唯一的身份来源。
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Iterator

#: 当前请求的账户名；未登录/非请求路径下为空串。
_current_account: contextvars.ContextVar[str] = contextvars.ContextVar(
    "kexi_current_account", default=""
)

#: 当前请求的来源 IP（2026-10-14 P5-E）。
#:
#: 放大模型额度用。同样**只在入口设一次**：额度判断发生在 LLM 客户端那一层
#: （见 src/llm/quota.py 的口径①），那里拿不到 Request 对象。
#: 空串 = 没有请求上下文（离线脚本 / 单测）→ 视为本机，不计入公网额度。
_current_ip: contextvars.ContextVar[str] = contextvars.ContextVar(
    "kexi_current_ip", default=""
)


def get_current_account() -> str:
    """当前请求的账户名；无上下文时返回空串。"""
    return _current_account.get()


def set_current_account(account: str):
    """设置当前账户，返回可用于还原的 token（务必在 finally 里还原）。"""
    return _current_account.set((account or "").strip())


def reset_current_account(token) -> None:
    _current_account.reset(token)


@contextmanager
def current_account(account: str) -> Iterator[None]:
    """临时把当前账户设为 ``account``（测试与非 HTTP 调用方用）。"""
    token = set_current_account(account)
    try:
        yield
    finally:
        reset_current_account(token)


def get_client_ip() -> str:
    """当前请求的来源 IP；无上下文时返回空串（= 本机，不计入公网额度）。"""
    return _current_ip.get()


def set_client_ip(ip: str):
    """设置来源 IP，返回可用于还原的 token（务必在 finally 里还原）。"""
    return _current_ip.set((ip or "").strip())


def reset_client_ip(token) -> None:
    _current_ip.reset(token)


def require_current_account() -> str:
    """取当前账户；为空则抛错。

    给"必须有身份才能做"的操作用：**宁可报错，也不要拿一个空身份去跑** ——
    空身份会一路走到连接器，最终表现为"用了全局默认账号"，那正是 P3 要根除的。
    """
    account = get_current_account()
    if not account:
        raise RuntimeError(
            "当前请求没有账户上下文（未登录或调用方未设置）——"
            "拒绝以空身份执行需要账户的操作"
        )
    return account
