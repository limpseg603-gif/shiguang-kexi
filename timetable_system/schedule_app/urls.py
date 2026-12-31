"""学生页面路由。

命名（``name=``）是模板 ``{% url %}`` 与视图 ``redirect()`` 的唯一来源 ——
两处都只写名字，不写路径字面量，改路径因此只改这一个文件。
"""

from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="index"),
    path("register/", views.register_view, name="register"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),

    # 课程
    path("courses/", views.course_list, name="course_list"),
    path("courses/add/", views.course_add, name="course_add"),
    path("courses/<int:course_id>/edit/", views.course_edit, name="course_edit"),
    path("courses/<int:course_id>/delete/", views.course_delete_single, name="course_delete_single"),
    path("courses/purge/", views.course_delete, name="course_delete"),

    # 课表
    path("schedule/", views.schedule_list, name="schedule_list"),
    path("schedule/add/<int:course_id>/", views.schedule_add, name="schedule_add"),
    path("schedule/remove/<int:schedule_id>/", views.schedule_remove, name="schedule_remove"),

    # 关系代数演示
    path("division/", views.division_query, name="division_query"),

    # 笔记
    path("notes/", views.note_list, name="note_list"),
    path("notes/public/", views.note_public, name="note_public"),
    path("notes/public/<int:note_id>/", views.note_detail, name="note_detail"),
    path("notes/create/", views.note_create, name="note_create"),
    path("notes/<int:note_id>/edit/", views.note_edit, name="note_edit"),
    path("notes/<int:note_id>/delete/", views.note_delete, name="note_delete"),

    # 讨论区
    path("chat/", views.chat_lobby, name="chat_lobby"),
    path("chat/<int:room_id>/", views.chat_room, name="chat_room"),
    path("chat/create/", views.chat_create_room, name="chat_create_room"),

    # 管理台
    path("manage/", views.admin_dashboard, name="admin_dashboard"),
    path("manage/users/", views.admin_user_list, name="admin_user_list"),
    path("manage/users/<int:profile_id>/toggle/", views.admin_user_toggle_role,
         name="admin_user_toggle_role"),
    path("manage/users/<int:profile_id>/reset/", views.admin_user_reset_points,
         name="admin_user_reset_points"),
    path("manage/users/<int:profile_id>/delete/", views.admin_user_delete,
         name="admin_user_delete"),
]
