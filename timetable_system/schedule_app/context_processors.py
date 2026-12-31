"""模板上下文 —— 品牌名与「回智能体」入口。

内嵌模式下页面在 ``/timetable/*`` 之下，学生需要一个回主站的入口；独立运行时
（``schedule_system.settings``）没有 ``AGENT_HOME_URL``，那就不显示 —— 而不是
显示一个指向 ``http://127.0.0.1:8000`` 的假链接（部署细节不该漏进页面）。
"""

from __future__ import annotations

from django.conf import settings


def site(request):
    return {
        "brand_name": "拾光课表",
        "brand_parent": "拾光 · 课隙",
        "agent_home_url": getattr(settings, "AGENT_HOME_URL", ""),
        "agent_api_url": getattr(settings, "AGENT_API_URL", ""),
        "embedded": bool(getattr(settings, "AGENT_HOME_URL", "")),
    }
