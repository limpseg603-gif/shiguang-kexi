"""导出账户供智能体一次性迁移（2026-10-14 一体化重构 P1）。

    python manage.py export_accounts --output ../data/_accounts_export.json

## 为什么由课表侧导出

口令哈希只有这里能拿到（Django 的 ``auth_user.password``）。智能体侧不装 MySQL
驱动 —— 它是「读 JSON」，不是「读数据库」。谁的地盘谁用谁的依赖。

## 安全性

输出文件含**口令哈希**（不是明文），但仍属敏感数据：
- 默认以 0600 权限写入；
- 迁移脚本导入后应删除该文件；
- 本命令**只读**，不改动课表任何数据。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "导出课表用户（用户名/昵称/角色/口令哈希）为 JSON，供智能体迁移账户"

    def add_arguments(self, parser):
        parser.add_argument(
            "--output", "-o",
            default="",
            help="输出文件路径；留空则打印到标准输出",
        )
        parser.add_argument(
            "--include-inactive",
            action="store_true",
            help="连 is_active=False 的账号一起导出（默认排除）",
        )

    def handle(self, *args, **options):
        qs = User.objects.all().order_by("username")
        if not options["include_inactive"]:
            qs = qs.filter(is_active=True)

        accounts = []
        skipped = []
        for user in qs:
            profile = getattr(user, "syhuser", None) or getattr(user, "syh_profile", None)
            if not user.password:
                # 空口令（例如从未设密码）—— 导出去也登录不了，如实记录
                skipped.append({"username": user.username, "reason": "口令为空"})
                continue
            accounts.append({
                "username": user.username,
                "nickname": (getattr(profile, "nickname", "") or user.get_full_name()
                             or user.username),
                "role": (getattr(profile, "role", "") or "student"),
                "password": user.password,
            })

        payload = {"accounts": accounts, "skipped": skipped}

        out = (options["output"] or "").strip()
        if not out:
            self.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            path = Path(out)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            try:
                os.chmod(path, 0o600)
            except OSError:
                # Windows 上 chmod 语义有限；失败不致命，但仍提示
                self.stderr.write(self.style.WARNING(
                    f"未能设置文件权限（{path}）—— 请自行确认该文件不外传"
                ))
            self.stdout.write(self.style.SUCCESS(
                f"已导出 {len(accounts)} 个账户 → {path}"
            ))

        if skipped:
            self.stdout.write(self.style.WARNING(
                f"跳过 {len(skipped)} 个不可用账号：" +
                ", ".join(f"{s['username']}({s['reason']})" for s in skipped)
            ))
