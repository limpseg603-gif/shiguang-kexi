"""账户体系 —— 智能体自己的身份源。

**方向**：智能体是唯一入口与唯一账户中心；课表不再参与身份判定
（它降级为智能体的子系统）。

- :mod:`src.auth.store` —— SQLite 账户存储与凭据校验
- :mod:`src.auth.passwords` —— scrypt 哈希 + Django PBKDF2 兼容校验
- :mod:`src.auth.legacy` —— 从拾光课表一次性导入存量账号

会话（签名 cookie）仍由 :mod:`src.api.session` 负责，本包只管「口令对不对」。
"""

from src.auth import passwords, store  # noqa: F401

__all__ = ["passwords", "store"]
