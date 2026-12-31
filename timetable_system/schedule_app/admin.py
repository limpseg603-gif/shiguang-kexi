"""Django 后台注册 —— 运维排查用，不是学生入口。"""

from django.contrib import admin

from .models import SyhChatMessage, SyhChatRoom, SyhCourse, SyhNote, SyhSchedule, SyhUser


@admin.register(SyhUser)
class SyhUserAdmin(admin.ModelAdmin):
    list_display = ("nickname", "user", "role", "points", "created_at")
    list_filter = ("role",)
    search_fields = ("nickname", "user__username")


@admin.register(SyhCourse)
class SyhCourseAdmin(admin.ModelAdmin):
    list_display = ("course_name", "semester", "week_day", "time_slot", "week_text",
                    "kind", "created_by")
    list_filter = ("semester", "kind", "week_day", "is_public")
    search_fields = ("course_name", "course_code", "teacher")


@admin.register(SyhSchedule)
class SyhScheduleAdmin(admin.ModelAdmin):
    list_display = ("user", "course", "semester", "created_at")
    list_filter = ("semester",)
    search_fields = ("user__username", "course__course_name")


@admin.register(SyhNote)
class SyhNoteAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "course", "is_shared", "updated_at")
    list_filter = ("is_shared",)
    search_fields = ("title", "content")


@admin.register(SyhChatRoom)
class SyhChatRoomAdmin(admin.ModelAdmin):
    list_display = ("name", "course", "is_general", "created_at")
    list_filter = ("is_general",)


@admin.register(SyhChatMessage)
class SyhChatMessageAdmin(admin.ModelAdmin):
    list_display = ("room", "user", "content", "created_at")
    search_fields = ("content",)
