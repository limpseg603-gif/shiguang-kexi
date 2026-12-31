"""课表工程总路由。

三类入口，顺序不能乱：

1. ``/admin/``      —— Django 自带后台（运维用）
2. ``/agent-bridge/`` —— 智能体调用面（只读 + 导入 + 学习块写入，全部需 Token）
3. ``/``            —— 学生页面（登录/课程/课表/笔记/讨论/管理台）

静态与媒体在内嵌模式下由智能体的 Starlette ``StaticFiles`` 提供
（``/timetable/static/*``），这里只在 ``DEBUG`` 时补一份开发态兜底。
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from agent_bridge import sso

urlpatterns = [
    path("admin/", admin.site.urls),
    path("agent-bridge/", include("agent_bridge.urls")),
    # SSO 消费页：智能体签发票据后跳这里（/timetable/sso/?ticket=...）
    path("sso/", sso.sso_consume, name="sso_consume"),
    path("", include("schedule_app.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
