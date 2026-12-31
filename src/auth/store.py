"""智能体自己的账户存储 —— SQLite，纯标准库。

## 为什么要有这一层

在此之前的登录链路是：

    /api/auth/login → 课表桥接 HTTP → Django authenticate() → MySQL

也就是说**智能体没有自己的账户**，身份判定整段外包给课表。后果有三：
① 课表不可达就登不进去；② 课表成了智能体的身份源（方向反了）；
③ 想做单进程/单端口部署时，被一个外部数据库卡住。

本模块把账户收回到智能体自己手里。存储用 **SQLite**（标准库自带、单文件、
无外部服务），符合项目「离线可跑、依赖最小」的取向。

## 口令

一律经 :mod:`src.auth.passwords`：
- 新账号 → scrypt
- 从课表迁移来的存量账号 → 保留 Django 的 ``pbkdf2_sha256$...`` 原文，
  校验时由 ``passwords.verify_password`` 走兼容分支，**学生不用改密码**。

本模块**只存哈希、不存明文**；登录成功后若哈希仍是旧格式，调用方可选择升级
（见 ``verify`` 的 ``upgrade_hash`` 参数）。

## 并发

每次操作新建连接并即用即关 —— 账户操作是低频、短事务，比维护连接池简单且更不易出错。
启用 WAL 让「读不阻塞写」。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from src.auth import passwords

#: 角色取值（与课表侧 syh_user.role 对齐）
ROLE_STUDENT = "student"
ROLE_ADMIN = "admin"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    username   TEXT PRIMARY KEY,
    nickname   TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL DEFAULT 'student',
    password   TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'local',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class AccountError(RuntimeError):
    """账户层错误（数据库不可用 / 参数非法）"""


def db_path():
    """账户库路径。

    优先级：环境变量 ``ACCOUNTS_DB`` → ``settings.accounts_db_path``。

    为什么先看环境变量：``settings`` 是**进程启动时冻结**的单例，测试把库指到
    临时文件（``monkeypatch.setenv("ACCOUNTS_DB", ...)``）之后它不会重算 ——
    于是"隔离"失效，测试会读写真实的 ``data/accounts.db``。
    每次调用重新读环境变量，隔离与部署覆盖（容器里换路径）都成立。
    """
    import os
    from pathlib import Path

    override = (os.environ.get("ACCOUNTS_DB") or "").strip()
    if override:
        return Path(override)

    from src.config import settings

    return settings.accounts_db_path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """建表（幂等）。"""
    try:
        with _connect() as conn:
            conn.executescript(_SCHEMA)
    except sqlite3.Error as exc:  # pragma: no cover - 环境级故障
        raise AccountError(f"账户库不可用：{exc}") from exc


def _row_to_dict(row: sqlite3.Row, *, with_password: bool = False) -> dict[str, Any]:
    data = {
        "username": row["username"],
        "nickname": row["nickname"],
        "role": row["role"],
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if with_password:
        data["password"] = row["password"]
    return data


def get(username: str, *, with_password: bool = False) -> Optional[dict[str, Any]]:
    """按用户名取账户；不存在返回 None。"""
    username = (username or "").strip()
    if not username:
        return None
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE username = ?", (username,)
        ).fetchone()
    return _row_to_dict(row, with_password=with_password) if row else None


def count() -> int:
    init_db()
    with _connect() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])


def list_all() -> list[dict[str, Any]]:
    init_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY username").fetchall()
    return [_row_to_dict(r) for r in rows]


def upsert(
    username: str,
    *,
    password: Optional[str] = None,
    nickname: str = "",
    role: str = ROLE_STUDENT,
    source: str = "local",
    password_hash: Optional[str] = None,
    overwrite_password: bool = True,
) -> dict[str, Any]:
    """新增或更新账户。

    ``password`` 传明文（本函数负责哈希）；``password_hash`` 传**已算好的哈希**
    （迁移时用 —— 存量账号不能也不需要重新哈希）。

    两者都没给且账户**不存在**时抛错：不允许建出「无口令」的账户。
    """
    username = (username or "").strip()
    if not username:
        raise AccountError("用户名不能为空")

    if password_hash is not None:
        # 不让「校验不出来的哈希」进库 —— 否则表现为"账号存在但永远登不上"，
        # 属于最难排查的一类静默错误（2026-10-14 回归测试抓到同样的坑）。
        if not passwords.is_valid_hash(password_hash):
            raise AccountError(f"口令哈希格式无法识别，拒绝入库：{username!r}")
        stored = password_hash
    elif password is not None:
        stored = passwords.hash_password(password)
    else:
        stored = None

    init_db()
    now = _now()
    with _connect() as conn:
        exists = conn.execute(
            "SELECT username FROM accounts WHERE username = ?", (username,)
        ).fetchone() is not None

        if exists:
            if stored is not None and overwrite_password:
                conn.execute(
                    "UPDATE accounts SET nickname=?, role=?, password=?, source=?,"
                    " updated_at=? WHERE username=?",
                    (nickname, role, stored, source, now, username),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET nickname=?, role=?, source=?, updated_at=?"
                    " WHERE username=?",
                    (nickname, role, source, now, username),
                )
        else:
            if stored is None:
                raise AccountError(f"新账户 {username!r} 必须提供口令")
            conn.execute(
                "INSERT INTO accounts"
                " (username, nickname, role, password, source, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (username, nickname, role, stored, source, now, now),
            )
    return get(username) or {}


def verify(username: str, password: str, *, upgrade_hash: bool = False) -> Optional[dict[str, Any]]:
    """校验凭据。

    成功返回**不含口令**的账户字典；失败返回 ``None``。
    **不抛异常**（凭据错误是常规路径，调用方只看真假）。

    ``upgrade_hash=True`` 时，若校验通过且原哈希是 Django 旧格式，
    就顺手升级成本项目的 scrypt —— 只在登录成功那一刻做，且只做一次。
    """
    username = (username or "").strip()
    if not username or not password:
        return None
    account = get(username, with_password=True)
    if not account:
        return None
    stored = str(account.get("password") or "")
    if not passwords.verify_password(password, stored):
        return None

    if upgrade_hash and passwords.needs_rehash(stored):
        # 升级失败不影响本次登录（已校验通过），只记录事实、不抛错
        try:
            set_password(username, password, source=account.get("source") or "local")
        except AccountError:
            pass

    account.pop("password", None)
    return account


def set_password(username: str, password: str, *, source: str = "local") -> None:
    """重置口令（scrypt 重新哈希）。"""
    username = (username or "").strip()
    if not username:
        raise AccountError("用户名不能为空")
    stored = passwords.hash_password(password)
    init_db()
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE accounts SET password=?, updated_at=? WHERE username=?",
            (stored, _now(), username),
        )
        if cur.rowcount == 0:
            raise AccountError(f"账户不存在：{username}")


def delete(username: str) -> bool:
    """删除账户；返回是否真的删掉了。"""
    init_db()
    with _connect() as conn:
        cur = conn.execute("DELETE FROM accounts WHERE username=?", (username.strip(),))
        return cur.rowcount > 0
