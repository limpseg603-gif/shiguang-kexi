"""拾光课表 —— 数据模型。

## 一条贯穿全表的约定：**解析结果由智能体侧算好写进来，本系统只读**

节次（``time_slot`` → 第几节）与周次（``week_text`` → 实际周集合）的解析算法只在
智能体侧实现一次（``src/scheduling/slots.py``）。课表侧把结果存进
``periods_csv`` / ``weeks_csv`` 两个字段，自己**不再解析**。

理由不是洁癖，而是两次真实事故：
* 两边各写一份解析 → 跨档课（周三 1-4 节）在周视图上直接消失；
* 两边各写一份周次规则 → 单双周课被按整段展开，真实课表误报 28 处冲突。

因此 ``period_numbers`` / ``occurs_in_week`` 只消费已有结果；解析结果缺失时
**如实退化**（回落到起止周 + 奇偶标记），而不是自己重新猜一遍。
"""

from __future__ import annotations

from django.contrib.auth.models import User
from django.db import models

# ── 星期 ──
WEEKDAY_CHOICES = (
    (1, "周一"),
    (2, "周二"),
    (3, "周三"),
    (4, "周四"),
    (5, "周五"),
    (6, "周六"),
    (7, "周日"),
)
WEEKDAY_NAMES = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# ── 周次奇偶 ──
PARITY_ALL = "all"
PARITY_ODD = "odd"
PARITY_EVEN = "even"
PARITY_CHOICES = (
    (PARITY_ALL, "每周"),
    (PARITY_ODD, "单周"),
    (PARITY_EVEN, "双周"),
)
PARITY_LABELS = {PARITY_ODD: "单周", PARITY_EVEN: "双周"}

# ── 课程种类 ──
KIND_COURSE = "course"
KIND_STUDY = "study"
KIND_CHOICES = (
    (KIND_COURSE, "教务课程"),
    (KIND_STUDY, "学习计划"),
)


def _int_csv(raw: str) -> list[int]:
    """``"1,2,3"`` → ``[1, 2, 3]``；非法片段直接跳过（脏数据不该让页面 500）。"""
    out: list[int] = []
    for piece in (raw or "").split(","):
        piece = piece.strip()
        if piece.isdigit():
            out.append(int(piece))
    return out


class SyhUser(models.Model):
    """学生档案（与 Django 内置 ``User`` 一对一）。

    口令哈希仍在 ``auth_user`` 里 —— 智能体侧登录时也是拿这一份哈希校验，
    所以两边的密码永远一致，不存在"改了一边另一边登不上"。
    """

    profile_id = models.AutoField(primary_key=True)
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="syh_profile", verbose_name="账号"
    )
    nickname = models.CharField("昵称", max_length=50)
    role = models.CharField(
        "角色",
        max_length=10,
        choices=(("student", "学生"), ("admin", "管理员")),
        default="student",
    )
    points = models.IntegerField("积分", default=0)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "syh_user"
        ordering = ["-created_at"]
        verbose_name = "学生档案"
        verbose_name_plural = "学生档案"

    def __str__(self) -> str:
        return f"{self.nickname}({self.user.username})"


class SyhCourse(models.Model):
    """课程 —— **一个上课时段一条记录**。

    同一门课若一周上三次（周一 1-2 节单周、周一 5-6 节、周二 1-2 节），就是三条
    记录、三个时段，各自有独立的周次规则。这是真实课表的样子，也是"按周显隐"
    能算对的前提。
    """

    course_id = models.AutoField(primary_key=True)
    course_name = models.CharField("课程名", max_length=100)
    course_code = models.CharField("课程代码", max_length=30, blank=True, default="")
    teacher = models.CharField("教师", max_length=50, blank=True, default="")
    classroom = models.CharField("教室", max_length=50, blank=True, default="")

    #: 节次原文（来自教务）。跨档课保留原文，例如「1-4节」
    time_slot = models.CharField("节次", max_length=20, blank=True, default="")
    #: 星期；``None`` 表示**还没排时间**的课（一键建课/待排课），周视图忽略它
    week_day = models.IntegerField(
        "星期", null=True, blank=True, choices=WEEKDAY_CHOICES
    )
    start_week = models.IntegerField("起始周", default=1)
    end_week = models.IntegerField("结束周", default=16)
    week_parity = models.CharField(
        "周次规则", max_length=8, choices=PARITY_CHOICES, default=PARITY_ALL
    )
    #: 周次原文（教务），可表达跳周，如「1-8,10-16」「1-15单」
    week_text = models.CharField("周次原文", max_length=50, blank=True, default="")

    # ── 智能体侧算好的解析结果（本系统只读）──
    weeks_csv = models.CharField("周集合", max_length=120, blank=True, default="")
    periods_csv = models.CharField("节次集合", max_length=60, blank=True, default="")

    semester = models.CharField("学期", max_length=20, db_index=True)
    credits = models.IntegerField("学分", default=2)
    description = models.TextField("课程简介", blank=True, default="")
    is_public = models.BooleanField("公开", default=True)

    kind = models.CharField(
        "种类", max_length=8, choices=KIND_CHOICES, default=KIND_COURSE
    )
    #: 学习块的回滚依据（= 学习目标名）。教务课程恒为空 —— 撤销永远删不到真课程
    source_ref = models.CharField("来源标记", max_length=100, blank=True, default="")

    created_by = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="created_courses", verbose_name="创建人"
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "syh_course"
        ordering = ["week_day", "time_slot"]
        verbose_name = "课程"
        verbose_name_plural = "课程"

    def __str__(self) -> str:
        return self.course_name

    # ── 派生属性 ──

    @property
    def period_numbers(self) -> list[int]:
        """该时段占用的节次序号（智能体侧写入的解析结果）。"""
        return _int_csv(self.periods_csv)

    @property
    def week_numbers(self) -> list[int]:
        """该时段实际会上的周次（智能体侧写入的解析结果）。"""
        return _int_csv(self.weeks_csv)

    def occurs_in_week(self, week: int) -> bool:
        """第 ``week`` 周是否要上这门课。

        优先用解析结果（``weeks_csv``，能精确表达跳周）；缺失时回落到
        「起止周 + 奇偶」—— 这是退化，不是重新实现解析（退化判定比原算法窄，
        只会少显示，不会凭空多显示一门不上的课）。
        """
        if not week or week < 1:
            return False
        weeks = self.week_numbers
        if weeks:
            return week in weeks
        if not (self.start_week and self.end_week):
            return False
        if not (self.start_week <= week <= self.end_week):
            return False
        if self.week_parity == PARITY_ODD:
            return week % 2 == 1
        if self.week_parity == PARITY_EVEN:
            return week % 2 == 0
        return True

    @property
    def parity_label(self) -> str:
        """「单周」/「双周」；每周返回空串（页面上不标）。"""
        return PARITY_LABELS.get(self.week_parity, "")

    @property
    def weekday_name(self) -> str:
        if self.week_day is None:
            return "未排时间"
        return WEEKDAY_NAMES[self.week_day] if 0 < self.week_day < 8 else ""

    @property
    def hue(self) -> int:
        """配色档位 0–5 —— 同一门课永远同一档。

        为什么不用随机数、也不用渲染顺序：同一门课在周一和周三的两个时段是
        **两条记录**，随机或按序取色会让它们在页面上变成两种颜色，
        学生反而以为看错了。这里用课名的稳定字符和取模：
        跨进程、跨请求、跨重启都不变（不能用内置 ``hash()``，
        它受 PYTHONHASHSEED 影响，重启就换色）。
        """
        return sum(ord(ch) for ch in (self.course_name or "")) % 6

    @property
    def week_display(self) -> str:
        """周次的**可读原文**：有教务原文就用原文，否则「1-16」并标奇偶。"""
        if self.week_text:
            return self.week_text
        base = f"{self.start_week}-{self.end_week}"
        return base + self.parity_label

    @property
    def is_study(self) -> bool:
        return self.kind == KIND_STUDY

    @property
    def can_locate(self) -> bool:
        """能否在周视图中定位到格子（有星期、有节次或解析结果）。"""
        return (
            self.week_day is not None
            and bool(self.time_slot.strip() or self.period_numbers)
        )


class SyhSchedule(models.Model):
    """选课关系（学生 ↔ 时段）。唯一键 ``(user, course, semester)`` 是幂等的依据。"""

    schedule_id = models.AutoField(primary_key=True)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="schedules", verbose_name="学生"
    )
    course = models.ForeignKey(
        SyhCourse, on_delete=models.CASCADE, related_name="schedules", verbose_name="课程"
    )
    semester = models.CharField("学期", max_length=20)
    created_at = models.DateTimeField("加入时间", auto_now_add=True)

    class Meta:
        db_table = "syh_schedule"
        # ⚠️ 这个唯一键是桥接「幂等导入」的全部依据
        unique_together = (("user", "course", "semester"),)
        # 默认排序会并入 distinct() 的 SELECT，查询方需先 order_by() 清空
        ordering = ["course__week_day", "course__time_slot"]
        verbose_name = "选课"
        verbose_name_plural = "选课"

    def __str__(self) -> str:
        return f"{self.user.username} - {self.course.course_name}"


class SyhNote(models.Model):
    """学习笔记。分享到公开区可获得积分。"""

    note_id = models.AutoField(primary_key=True)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="notes", verbose_name="作者"
    )
    course = models.ForeignKey(
        SyhCourse,
        on_delete=models.CASCADE,
        related_name="notes",
        null=True,
        blank=True,
        verbose_name="关联课程",
    )
    title = models.CharField("标题", max_length=100)
    content = models.TextField("正文")
    is_shared = models.BooleanField("公开分享", default=False)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "syh_note"
        ordering = ["-updated_at"]
        verbose_name = "笔记"
        verbose_name_plural = "笔记"

    def __str__(self) -> str:
        return self.title


class SyhChatRoom(models.Model):
    """讨论区。``is_general=True`` 的综合大厅全局唯一。"""

    room_id = models.AutoField(primary_key=True)
    name = models.CharField("名称", max_length=60)
    course = models.ForeignKey(
        SyhCourse,
        on_delete=models.CASCADE,
        related_name="chat_rooms",
        null=True,
        blank=True,
        verbose_name="关联课程",
    )
    is_general = models.BooleanField("综合大厅", default=False)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "syh_chat_room"
        ordering = ["-created_at"]
        verbose_name = "讨论区"
        verbose_name_plural = "讨论区"

    def __str__(self) -> str:
        return self.name


class SyhChatMessage(models.Model):
    """讨论区消息（文本 + 可选图片）。"""

    message_id = models.AutoField(primary_key=True)
    room = models.ForeignKey(
        SyhChatRoom, on_delete=models.CASCADE, related_name="messages", verbose_name="讨论区"
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="chat_messages", verbose_name="发送人"
    )
    content = models.TextField("内容", blank=True, default="")
    image = models.ImageField("图片", upload_to="chat_images/%Y/%m/", blank=True, null=True)
    created_at = models.DateTimeField("发送时间", auto_now_add=True)

    class Meta:
        db_table = "syh_chat_message"
        ordering = ["created_at"]
        verbose_name = "消息"
        verbose_name_plural = "消息"

    def __str__(self) -> str:
        return f"{self.user.username}: {self.content[:20]}"
