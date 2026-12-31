"""存量账号迁移 —— 把拾光课表的用户导入智能体自己的账户库。

## 为什么要迁

一体化重构前，登录是「智能体问课表」。重构后账户归智能体，
所以要一次性把课表的 ``auth_user`` + ``syh_user`` 搬过来。

## 怎么迁（关键是**不改密码**）

课表侧是 Django，口令哈希形如 ``pbkdf2_sha256$<iter>$<salt>$<hash>``。
本模块**原样搬运这个字符串**，校验交给 :mod:`src.auth.passwords` 的兼容分支 ——
于是学生**用原来的密码就能登进智能体**，不需要重置。

## 为什么导出走「课表跑 Django、智能体读 JSON」

智能体侧**不装 MySQL 驱动**（那就是又把它绑回数据库）。所以：
课表用自己的 venv 与 Django ORM 导出 JSON（``manage.py export_accounts``），
智能体只读这个 JSON 文件。谁的地盘谁用谁的依赖，两边都不越界。

## 安全

导出文件含**口令哈希**，属敏感数据：
- 默认写到项目 ``data/`` 下的临时文件，导入完成后由调用方删除；
- 权限按 0600 创建（见 :func:`load_dump` 的说明，写入由导出侧负责）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from src.auth import passwords, store

#: 允许的角色（防止把课表里的脏值原样灌进来）
_ALLOWED_ROLES = {store.ROLE_STUDENT, store.ROLE_ADMIN}


class LegacyImportError(RuntimeError):
    """导出文件不可用（缺失 / 格式不对）"""


def load_dump(path: str | Path) -> list[dict[str, Any]]:
    """读取导出 JSON。

    接受两种形状：``[{...}, {...}]`` 或 ``{"accounts": [...]}``。
    缺字段/类型不对的记录**不静默丢弃** —— 由 :func:`import_records` 计入 ``unusable``。
    """
    p = Path(path)
    if not p.exists():
        raise LegacyImportError(f"导出文件不存在：{p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise LegacyImportError(f"导出文件不是合法 JSON：{exc}") from exc

    if isinstance(raw, dict):
        raw = raw.get("accounts")
    if not isinstance(raw, list):
        raise LegacyImportError("导出文件结构不对：期望数组或 {\"accounts\": [...]}")
    return [r for r in raw if isinstance(r, dict)]


def import_records(
    records: Iterable[dict[str, Any]],
    *,
    dry_run: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """把导出记录写入账户库。

    - 口令一律**原样搬运哈希**（不重新哈希、不要求改密）；
    - ``overwrite=False``（默认）时，**已存在的账户不动**（幂等，可重复跑）；
    - ``dry_run=True`` 只统计不落库。

    返回统计：``{total, created, updated, kept, unusable, reasons}``。
    ``unusable`` 与 ``reasons`` 如实列出，便于人工核对 —— 不静默跳过。
    """
    total = created = updated = kept = 0
    unusable: list[dict[str, str]] = []

    for rec in records:
        total += 1
        username = str(rec.get("username") or "").strip()
        stored = str(rec.get("password") or "").strip()
        if not username:
            unusable.append({"username": "", "reason": "缺 username"})
            continue
        if not stored:
            unusable.append({"username": username, "reason": "缺口令哈希"})
            continue
        if not passwords.is_valid_hash(stored):
            # 结构上就不是哈希（明文 / 残缺串 / 未知算法）—— 导进来也永远校验不了。
            # 用 is_valid_hash 而不是 needs_rehash：后者只回答"是不是 scrypt"，
            # 会把明文字符串也判成可迁移（2026-10-14 由回归测试抓到的缺陷）。
            unusable.append({"username": username, "reason": "口令格式无法识别"})
            continue

        role = str(rec.get("role") or "").strip()
        if role not in _ALLOWED_ROLES:
            role = store.ROLE_STUDENT
        nickname = str(rec.get("nickname") or "").strip()

        existing = store.get(username)
        if existing and not overwrite:
            kept += 1
            continue

        if dry_run:
            (updated if existing else created)
            if existing:
                updated += 1
            else:
                created += 1
            continue

        store.upsert(
            username,
            password_hash=stored,
            nickname=nickname,
            role=role,
            source="timetable",
            overwrite_password=True,
        )
        if existing:
            updated += 1
        else:
            created += 1

    return {
        "total": total,
        "created": created,
        "updated": updated,
        "kept": kept,
        "unusable": len(unusable),
        "reasons": unusable,
        "dry_run": dry_run,
    }
