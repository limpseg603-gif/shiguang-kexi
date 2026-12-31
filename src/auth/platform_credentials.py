"""账户级学习通凭据（P3 一体化）。

## 解决什么问题

P3 之前，学习通账号来自 ``.env`` 的 ``CHAOXING_USERNAME/PASSWORD`` —— **全局一份**。
后果是：谁登录智能体，系统都用**同一个人的**学习通账号去抓数据。
单人自用看不出问题；一旦有第二个学生，就是**把 A 的作业与成绩给 B 看**。

本模块把凭据变成**按账户一份**，且沿用项目既有的加密封装
（:mod:`src.security.secret_store`：scrypt 派生 + HMAC 认证加密）。

## 存放位置：与既有加密会话**同一目录、同一把密钥**

密文放在 ``data/chaoxing_session/``（即 ``secret_store.session_dir()``）之下，
文件名 ``chaoxing_cred_<account>.json.enc``。

**为什么不另开一个目录**：``secret_store`` 的密钥是**按目录**存放的
（``key_path(directory)``）。换目录会现场生成一把新密钥 —— 于是原有的
``state_student.json.enc`` 再也解不开，等于把已登录的会话白白作废。

## 纪律：不回落

未绑定就是未绑定 —— ``load()`` 返回 ``None``，由调用方给出可读提示。
**绝不回落到 ``.env`` 的全局账号**：那正是"静默用别人的身份"的来源。
（脚本/CLI 路径仍可用全局账号，但那是**显式**传入 ``account=None`` 时的事，
见 ``src/connectors/chaoxing.py``。）
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from loguru import logger

from src.security import secret_store

#: 文件名前缀（与学习通的会话文件同目录，靠前缀区分用途）
_PREFIX = "chaoxing_cred_"


class PlatformCredentialError(RuntimeError):
    """凭据存取失败（密文损坏 / 密钥不可用）"""


def _base(account: str) -> Path:
    """该账户凭据的**逻辑基名**（``credential_path`` 会加 ``.enc``）。"""
    account = (account or "").strip()
    if not account:
        raise PlatformCredentialError("账户名为空，拒绝定位凭据文件")
    # 账户名会被写进文件名：挡掉路径分隔符，避免越出凭据目录
    if any(sep in account for sep in ("/", "\\", "..", ":", "*", "?", '"', "<", ">", "|")):
        raise PlatformCredentialError(f"账户名含非法字符，拒绝用作文件名：{account!r}")
    return secret_store.session_dir() / f"{_PREFIX}{account}.json"


def path_for(account: str) -> Path:
    """该账户凭据的密文路径（诊断/展示用，不含内容）。"""
    return secret_store.credential_path(_base(account))


def exists(account: str) -> bool:
    try:
        return secret_store.credential_exists(_base(account))
    except PlatformCredentialError:
        return False


def save(account: str, username: str, password: str) -> Path:
    """写入（或覆盖）账户的学习通凭据，返回密文路径。"""
    username = (username or "").strip()
    if not username or not password:
        raise PlatformCredentialError("学习通账号与密码都不能为空")
    target = path_for(account)
    secret_store.write_json(
        target,
        {"username": username, "password": password},
        directory=secret_store.session_dir(),
    )
    logger.info(f"🔐 已保存学习通凭据：账户={account} 学习通账号={username}")
    return target


def load(account: str) -> Optional[tuple[str, str]]:
    """读取该账户的学习通凭据。

    未绑定返回 ``None``（不抛错 —— "没绑"是常规状态，不是故障）。
    密文损坏/密钥不可用则**抛错**：那是真故障，不能伪装成"没绑"。
    """
    if not exists(account):
        return None
    try:
        payload, _was_plain = secret_store.read_json(
            path_for(account), directory=secret_store.session_dir()
        )
    except secret_store.SecretStoreError as exc:
        raise PlatformCredentialError(
            f"账户 {account} 的学习通凭据无法解密：{exc}"
        ) from exc

    if not isinstance(payload, dict):
        raise PlatformCredentialError(f"账户 {account} 的学习通凭据结构不对")
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        raise PlatformCredentialError(f"账户 {account} 的学习通凭据不完整")
    return username, password


def delete(account: str) -> bool:
    """解除绑定（删除密文）。返回是否真的删掉了。"""
    target = path_for(account)
    if not target.exists():
        return False
    target.unlink()
    logger.info(f"🔓 已解除学习通绑定：账户={account}")
    return True


def bound_accounts() -> list[str]:
    """已绑定学习通的账户名（只列名字，不读内容）。"""
    directory = secret_store.session_dir()
    if not directory.exists():
        return []
    names = []
    for f in sorted(directory.glob(f"{_PREFIX}*.json.enc")):
        names.append(f.name[len(_PREFIX): -len(".json.enc")])
    return names
