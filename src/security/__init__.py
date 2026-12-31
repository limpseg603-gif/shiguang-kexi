"""安全存储层。

对外只暴露 :mod:`src.security.secret_store` —— 学习通会话与账户凭据的
加解密、路径推导、明文迁移都收口在它一个文件里，避免「加解密逻辑散落多处」
导致某一条路径漏加密。
"""

from __future__ import annotations

from src.security import secret_store

__all__ = ["secret_store"]
