"""表单 —— 注册 / 登录 / 课程 / 笔记。

课表侧只做**页面表单**；桥接（``/agent-bridge/``）不吃表单，它自己解 JSON，
两边的校验口径因此不同：表单给人的是"字段级的可读提示"，桥接给调用方的是
``{"error", "detail"}``。**不要**把桥接的严格校验当表单校验用，反之亦然。
"""

from __future__ import annotations

from django import forms
from django.contrib.auth.models import User

from .models import SyhCourse, SyhNote


class BootstrapMixin:
    """给全部字段的 widget 注入 Bootstrap 5 的类。

    为什么在表单层做、而不是在模板里逐字段写：
    模板里 `{{ field }}` 输出的 attrs 由 widget 决定，模板无法追加 class
    （除非自己拼 HTML，那就丢掉了 Django 的 id/name/校验态绑定）。
    在 widget 上注一次，模板侧就能直接用 `{{ field }}` + `form-label`，
    且新增表单自动继承同一套观感 —— 这与原版 base.css 里对
    `.form-control / .form-select / .form-label` 的定制是对应的。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, (forms.CheckboxInput, forms.RadioSelect)):
                add = "form-check-input"
            elif isinstance(widget, (forms.CheckboxSelectMultiple,)):
                add = "form-check-input"
            elif isinstance(widget, (forms.Select, forms.SelectMultiple)):
                add = "form-select"
            else:
                add = "form-control"
            existing = widget.attrs.get("class", "")
            if add not in existing.split():
                widget.attrs["class"] = f"{existing} {add}".strip()

            # 空选项中文化（2026-10-26）
            # blank=True 的 choices 字段与 ModelChoiceField 会自动带一个空项，
            # 其文案是框架默认的英文占位（渲染出来是「- Select an option -」），
            # 中文界面里非常突兀。这里统一改成「选择{字段名}」。
            if isinstance(field, forms.ModelChoiceField):
                field.empty_label = "选择" + (field.label or "选项")
            else:
                try:
                    pairs = list(field.choices)
                except (TypeError, AttributeError):
                    pairs = []
                if pairs and any(value == "" for value, _ in pairs):
                    field.choices = [("", "选择" + (field.label or "选项"))] + [
                        (value, label) for value, label in pairs if value != ""
                    ]

    @property
    def has_errors(self) -> bool:
        return any(self.errors.values())


class RegisterForm(BootstrapMixin, forms.ModelForm):
    """注册表单：账号 + 邮箱 + 昵称 + 两次密码。

    字段与文案**逐字对齐公网原版**（2026-10-26 从公网注册页 HTML 取回）：
    原版有独立的「邮箱」字段，且确认密码的字段名是 ``password_confirm``
    （重建期写成了 ``password2``）。改名是为了让「原版一样」不再是一句口号 ——
    现在模板可以照原版逐行写，不必为字段名做翻译。
    """

    email = forms.EmailField(
        label="邮箱",
        required=False,
        widget=forms.EmailInput(attrs={"placeholder": "请输入邮箱"}),
    )
    nickname = forms.CharField(
        label="昵称", max_length=50,
        widget=forms.TextInput(attrs={"placeholder": "请输入你的昵称"}),
    )
    password = forms.CharField(
        label="密码", min_length=6,
        widget=forms.PasswordInput(attrs={"placeholder": "请输入密码（至少6位）"}),
    )
    password_confirm = forms.CharField(
        label="确认密码",
        widget=forms.PasswordInput(attrs={"placeholder": "请再次输入密码"}),
    )

    class Meta:
        model = User
        fields = ("username",)
        labels = {"username": "用户名"}
        widgets = {
            "username": forms.TextInput(attrs={"placeholder": "请输入用户名"}),
        }

    def clean_username(self) -> str:
        username = self.cleaned_data["username"].strip()
        if len(username) < 3:
            raise forms.ValidationError("账号至少 3 个字符")
        if User.objects.filter(username=username).exists():
            raise forms.ValidationError("这个账号已被注册")
        return username

    def clean(self) -> dict:
        cleaned = super().clean()
        pwd = cleaned.get("password")
        pwd2 = cleaned.get("password_confirm")
        if pwd and pwd2 and pwd != pwd2:
            self.add_error("password_confirm", "两次输入的密码不一致")
        return cleaned


class LoginForm(BootstrapMixin, forms.Form):
    username = forms.CharField(
        label="用户名", widget=forms.TextInput(attrs={"placeholder": "请输入用户名"})
    )
    password = forms.CharField(
        label="密码", widget=forms.PasswordInput(attrs={"placeholder": "请输入密码"})
    )


class CourseForm(BootstrapMixin, forms.ModelForm):
    """课程表单（页面手工建课）。时间先留空也允许 —— 那就是「待排课」。"""

    class Meta:
        model = SyhCourse
        fields = (
            "course_name",
            "course_code",
            "teacher",
            "classroom",
            "time_slot",
            "week_day",
            "start_week",
            "end_week",
            "week_parity",
            "week_text",
            "semester",
            "credits",
            "description",
            "is_public",
        )
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "semester": forms.TextInput(attrs={"placeholder": "2025-2026-2"}),
            "time_slot": forms.TextInput(attrs={"placeholder": "如 1-2节"}),
            "week_text": forms.TextInput(attrs={"placeholder": "可留空，如 1-8,10-16"}),
        }

    def clean(self) -> dict:
        cleaned = super().clean()
        start, end = cleaned.get("start_week"), cleaned.get("end_week")
        if start and end and start > end:
            self.add_error("end_week", "结束周不能早于起始周")
        return cleaned


class NoteForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = SyhNote
        fields = ("course", "title", "content", "is_shared")
        widgets = {
            "content": forms.Textarea(attrs={"rows": 8}),
            "title": forms.TextInput(attrs={"placeholder": "一句话说清这篇笔记讲什么"}),
        }
