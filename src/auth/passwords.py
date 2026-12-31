"""口令哈希与校验 —— 纯标准库，**零新增依赖**。

## 两种存储格式并存

本项目要同时面对两类账号：

1. **新账号**（智能体自建）—— 用本模块的 ``scrypt`` 格式：
   ``scrypt$<n>$<r>$<p>$<salt_b64>$<hash_b64>``
   选 scrypt 的理由与 ``secret_store`` 一致：标准库自带、内存硬、无需引第三方包。

2. **存量账号**（从拾光课表迁移）—— 课表侧是 Django，口令是
   ``pbkdf2_sha256$<iterations>$<salt>$<hash>``。
   **本模块直接复刻 Django 的校验算法**（同一套 PBKDF2-HMAC-SHA256 + base64），
   因此迁移过来的学生**不需要改密码**。这是刻意的：让迁移对使用者零感知，
   而不是给每个人发一次重置链接。

## 为什么不去 import Django 的 make_password / check_password

那会把「智能体登录」重新绑回 Django（也就是绑回课表项目）。本模块的存在意义
恰恰是**把口令校验从课表里摘出来**，所以只借算法、不借实现。

## 时间安全

比较一律走 :func:`hmac.compare_digest`，不做 ``==`` 短路比较。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

#: scrypt 参数。n=2^14 时内存约 16 MB，单次约 30–60 ms —— 登录量级完全够用，
#: 又远高于「明文/单轮 SHA」的可爆破线。
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_PREFIX = "scrypt"

#: Django 侧的算法名 → hashlib 摘要算法
_DJANGO_PBKDF2 = {
    "pbkdf2_sha256": "sha256",
    "pbkdf2_sha1": "sha1",
}


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _b64d_strict(text: str) -> bytes:
    """严格 base64 解码（拒绝非字母表字符），供格式校验使用。

    ``base64.b64decode`` 默认会把非法字符**静默丢弃**，于是 ``"plaintext"``
    之类也能"解码成功" —— 校验就形同虚设。这里必须严格。
    """
    return base64.b64decode(text.encode("ascii"), validate=True)


# ─────────────────────────────────────────────
# 自建格式：scrypt
# ─────────────────────────────────────────────

def hash_password(password: str) -> str:
    """把明文口令哈希成可入库的字符串（scrypt）。"""
    if not isinstance(password, str) or not password:
        raise ValueError("口令不能为空")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return "$".join([
        _SCRYPT_PREFIX,
        str(_SCRYPT_N), str(_SCRYPT_R), str(_SCRYPT_P),
        _b64e(salt), _b64e(digest),
    ])


def _verify_scrypt(password: str, stored: str) -> bool:
    parts = stored.split("$")
    if len(parts) != 6:
        return False
    _, n_s, r_s, p_s, salt_b64, hash_b64 = parts
    try:
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = _b64d(salt_b64)
        expected = _b64d(hash_b64)
    except (ValueError, TypeError):
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected)
        )
    except (ValueError, MemoryError):
        # 参数被改坏（例如 n 不是 2 的幂）—— 当作校验失败，不要抛栈到登录接口
        return False
    return hmac.compare_digest(actual, expected)


# ─────────────────────────────────────────────
# 存量格式：Django pbkdf2
# ─────────────────────────────────────────────

def _verify_django_pbkdf2(password: str, stored: str) -> bool:
    """复刻 ``django.contrib.auth.hashers.PBKDF2PasswordHasher.verify``。

    格式：``<algorithm>$<iterations>$<salt>$<hash>``；散列是
    ``base64(pbkdf2_hmac(digest, password, salt, iterations))``。
    """
    parts = stored.split("$")
    if len(parts) != 4:
        return False
    algorithm, iterations_s, salt, hash_b64 = parts
    digest = _DJANGO_PBKDF2.get(algorithm)
    if digest is None:
        return False
    try:
        iterations = int(iterations_s)
    except ValueError:
        return False
    if iterations <= 0:
        return False
    try:
        expected = _b64d(hash_b64)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac(
        digest, password.encode("utf-8"), salt.encode("utf-8"), iterations
    )
    return hmac.compare_digest(actual, expected)


def looks_like_django_hash(stored: str) -> bool:
    """判断是否为本模块能校验的 Django 哈希（供迁移脚本统计用）。"""
    return stored.split("$", 1)[0] in _DJANGO_PBKDF2


# ─────────────────────────────────────────────
# 统一入口
# ─────────────────────────────────────────────

def verify_password(password: str, stored: str) -> bool:
    """按存储格式自动分派校验；无法识别的格式一律返回 False（**不静默通过**）。"""
    if not password or not stored:
        return False
    stored = stored.strip()
    if stored.startswith(_SCRYPT_PREFIX + "$"):
        return _verify_scrypt(password, stored)
    if looks_like_django_hash(stored):
        return _verify_django_pbkdf2(password, stored)
    return False


def needs_rehash(stored: str) -> bool:
    """是否应把该哈希升级为自建 scrypt 格式。

    迁移过来的 Django 哈希仍可校验，但若学生登录成功，可以顺手升级成 scrypt
    —— **仅在调用方显式这么做时**，本模块不擅自改写存储。
    """
    return not (stored or "").strip().startswith(_SCRYPT_PREFIX + "$")


def is_valid_hash(stored: str) -> bool:
    """该字符串是否是**本模块能校验**的哈希。

    与 :func:`needs_rehash` 的区别很重要：``needs_rehash("一段明文")`` 也返回 True
    （它只回答「是不是 scrypt 格式」），而本函数回答「结构上是不是一个哈希」。

    迁移时**必须**用本函数把关：否则明文或残缺串会被当成 Django 哈希写进库，
    等学生登录时才发现校验永远失败 —— 那正是「静默接受坏数据」。

    只做结构校验（段数 / 参数可解析 / base64 可解码），不尝试校验口令。
    """
    stored = (stored or "").strip()
    if not stored:
        return False

    if stored.startswith(_SCRYPT_PREFIX + "$"):
        parts = stored.split("$")
        if len(parts) != 6:
            return False
        try:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            _b64d_strict(parts[4])
            _b64d_strict(parts[5])
        except (ValueError, TypeError):
            return False
        return n > 0 and r > 0 and p > 0

    parts = stored.split("$")
    if len(parts) != 4:
        return False
    algorithm, iterations_s, salt, hash_b64 = parts
    if algorithm not in _DJANGO_PBKDF2 or not salt:
        return False
    try:
        iterations = int(iterations_s)
        _b64d_strict(hash_b64)
    except (ValueError, TypeError):
        return False
    return iterations > 0
