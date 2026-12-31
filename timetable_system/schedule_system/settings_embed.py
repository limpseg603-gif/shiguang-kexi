"""嵌入模式设置 —— 课表作为智能体的子系统运行（同源 ``/timetable/*``）。

## 为什么单独一个 settings 模块

2026-10-14 一体化重构（P2）：课表不再是独立进程，而是挂在智能体进程里的子系统
（由 ``src/timetable_embed.py`` 挂到 ``/timetable``）。此时有三件事必须与独立运行不同：

1. **URL 前缀**：页面里的链接得带上 ``/timetable``，否则浏览器会去请求智能体的
   同名路径（``/login``、``/schedule``）—— 那是**另一个应用**，会把用户带到错误的地方。
2. **静态与媒体**：``{% static %}`` 生成的地址必须落在挂载点之下，否则会撞上
   智能体自己的 ``/static``。
3. **回主站与调智能体 API**：同源之后不需要绝对地址，也**不应该**再写死
   ``http://127.0.0.1:8000`` —— 那会把"部署细节"漏进页面。

**做法**：``from .settings import *`` 后只覆盖上述几项，**不编辑原 settings.py**
（独立运行 ``manage.py runserver`` 时仍走原文件，行为一字不变）。

## URL 前缀由谁负责

不在这里设 ``FORCE_SCRIPT_NAME``：挂载层（``src/timetable_embed.py``）把
``root_path`` 交给 Django，Django 自己会用它作为 script prefix，``{% url %}`` /
``reverse()`` 因此自动带上 ``/timetable``。只设一处，避免"两个地方都管前缀"。
"""

import os

from .settings import *  # noqa: F401,F403  （继承全部原有配置）

#: 挂载前缀 —— 与 `src/timetable_embed.py` 里的 MOUNT_PREFIX 必须一致
_PATH_PREFIX = "/timetable"

# 调试页关掉（2026-10-14 P5）。
#
# 继承来的 `DEBUG = True` 是 `manage.py runserver` 的开发态。内嵌之后 Django
# 活在公网域名后面，**一旦任何视图报错，Django 的调试页会把完整 traceback、
# 源码片段与 settings 摘要回给访客** —— 这是一条实打实的信息泄漏，而不是
# "看起来不专业"而已。
#
# 关掉不影响页面样式：静态资源由挂载层的 Starlette StaticFiles 提供
# （`/timetable/static/*`），根本不经过 Django 的 staticfiles 开发态处理。
# `ALLOWED_HOSTS = ['*']` 已在下方显式声明，满足 DEBUG=False 的前提。
#
# 仍可临时打开排查：设 `TT_DEBUG=true`。
DEBUG = os.environ.get("TT_DEBUG", "").strip().lower() in ("1", "true", "yes")

# 静态 / 媒体：放在挂载点之下，避免与智能体自身的 /static 相撞。
# 由挂载层用 Starlette 的 StaticFiles 提供服务（嵌入模式下没有 runserver 的静态处理）。
STATIC_URL = f"{_PATH_PREFIX}/static/"
MEDIA_URL = f"{_PATH_PREFIX}/media/"

# 登录相关：Django 自己的登录页也退到挂载点之下。
# 正常路径走智能体登录 → 免密票据，学生看不到这一页；保留它是为了让
# 「Django 侧仍有独立的登录能力」（例如直接用 /timetable/admin/）。
LOGIN_URL = f"{_PATH_PREFIX}/login/"
LOGIN_REDIRECT_URL = f"{_PATH_PREFIX}/"
LOGOUT_REDIRECT_URL = f"{_PATH_PREFIX}/"

# 同源：回主站是根路径，调智能体 API 走同源 /api。
AGENT_HOME_URL = "/"
AGENT_API_URL = "/api"

# 同源部署下 Host 由智能体透传，保持宽松即可（与原 settings 一致，此处显式声明以免将来收紧时漏掉）
ALLOWED_HOSTS = ["*"]
