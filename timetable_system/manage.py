#!/usr/bin/env python
"""拾光课表 —— Django 管理入口。

独立运行（8080）：
    .venv/Scripts/python.exe manage.py runserver 127.0.0.1:8080

内嵌运行：由智能体的 ``src/timetable_embed.py`` 用
``DJANGO_SETTINGS_MODULE=schedule_system.settings_embed`` 初始化，不再走本文件。
"""

import os
import sys


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "schedule_system.settings")
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:  # pragma: no cover - 环境缺失时给人话
        raise ImportError(
            "无法导入 Django。请确认当前解释器是合并后的运行环境"
            "（需同时具备 FastAPI 与 Django/channels/daphne）。"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
