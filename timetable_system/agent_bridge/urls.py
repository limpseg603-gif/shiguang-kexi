"""桥接路由 —— 全部在 ``/agent-bridge/`` 之下，全部需 Token（除 SSO 消费页）。"""

from django.urls import path

from . import sso, views

urlpatterns = [
    path("ping/", views.ping, name="bridge_ping"),
    path("semesters/", views.semesters, name="bridge_semesters"),
    path("courses/", views.courses, name="bridge_courses"),
    path("import/", views.import_courses, name="bridge_import"),
    path("create/", views.create_courses, name="bridge_create"),
    path("study-blocks/create/", views.study_blocks_create, name="bridge_study_blocks_create"),
    path("study-blocks/clear/", views.study_blocks_clear, name="bridge_study_blocks_clear"),
    path("verify/", sso.verify, name="bridge_verify"),
    path("sso-ticket/", sso.sso_ticket, name="bridge_sso_ticket"),
]
