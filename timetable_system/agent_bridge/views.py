"""Agent Bridge 视图：只读课表 + 导入选课。

端点（前缀 /agent-bridge/，全部需 X-Agent-Token）：
  GET  ping/                  鉴权与可用性探测
  GET  semesters/?username=   该学生的学期清单（含不规范值提示）
  GET  courses/?username=&semester=
                              该学生的课程（原始字段，含 time_slot 原文）
  POST import/                批量导入课程到该学生的课表（幂等）

幂等策略：syh_schedule 上有唯一键 (user_id, course_id, semester)，
故用 get_or_create 即可；syh_course 无唯一约束，按业务字段元组查找复用。
"""

from __future__ import annotations

import json
import re

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from schedule_app.models import SyhCourse, SyhSchedule

from .auth import require_token

BRIDGE_VERSION = "1.0"

#: 学期格式：YYYY-YYYY-N（N ∈ 1..3，年份连续）
SEMESTER_RE = re.compile(r"^(\d{4})-(\d{4})-([123])$")

#: 节次允许的写法：1-2节 / 3节 / 1-2,5-6节（智能体侧再做区间解析）
TIME_SLOT_RE = re.compile(r"^[0-9,\-]+节$")

MAX_WEEKS = 30


def _body(request) -> dict:
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _err(code: str, detail: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"error": code, "detail": detail}, status=status)


def _semester_valid(semester: str) -> bool:
    m = SEMESTER_RE.match(semester)
    if not m:
        return False
    y1, y2, _ = m.groups()
    return int(y2) == int(y1) + 1


def _resolve_user(username: str):
    if not username:
        return None
    return User.objects.filter(username=username).first()


def _course_payload(schedule: SyhSchedule) -> dict:
    c = schedule.course
    return {
        "schedule_id": schedule.schedule_id,
        "course_id": c.course_id,
        "course_name": c.course_name,
        "course_code": c.course_code,
        "teacher": c.teacher,
        "classroom": c.classroom,
        "time_slot": c.time_slot,
        "week_day": c.week_day,
        "start_week": c.start_week,
        "end_week": c.end_week,
        # 周次规则（2026-09-18 新增）：week_text 是教务原文，可表达单双周与跳周；
        # week_parity 是便捷标记。智能体侧优先用 week_text。
        "week_text": c.week_text,
        "week_parity": c.week_parity,
        # 解析结果（由智能体侧算好写入；本系统只读，供 /schedule/ 按周筛选与跨档占用）
        "weeks_csv": c.weeks_csv,
        "periods_csv": c.periods_csv,
        "semester": schedule.semester,
        "credits": c.credits,
    }


# ═══════════════════════════════════════
# 探测
# ═══════════════════════════════════════

@require_http_methods(["GET"])
@require_token
def ping(request):
    return JsonResponse({
        "ok": True,
        "service": "agent_bridge",
        "version": BRIDGE_VERSION,
        "courses": SyhCourse.objects.count(),
        "schedules": SyhSchedule.objects.count(),
    })


# ═══════════════════════════════════════
# 读：学期与课程
# ═══════════════════════════════════════

@require_http_methods(["GET"])
@require_token
def semesters(request):
    username = (request.GET.get("username") or "").strip()
    user = _resolve_user(username)
    if user is None:
        return _err("user_not_found", f"用户不存在：{username!r}", 404)

    # 注意：SyhSchedule.Meta 带默认 ordering，直接 distinct() 会把排序列并入
    # SELECT 从而无法去重（Django 经典坑），故先 order_by() 清空排序再 distinct()。
    raw = list(
        SyhSchedule.objects.filter(user=user)
        .order_by()
        .values_list("semester", flat=True)
        .distinct()
    )
    return JsonResponse({
        "username": user.username,
        "semesters": sorted(raw),
        # 不规范学期如实上报，由智能体侧决定是否纳入排程
        "invalid_semesters": sorted(s for s in raw if not _semester_valid(s)),
    })


@require_http_methods(["GET"])
@require_token
def courses(request):
    username = (request.GET.get("username") or "").strip()
    semester = (request.GET.get("semester") or "").strip()
    user = _resolve_user(username)
    if user is None:
        return _err("user_not_found", f"用户不存在：{username!r}", 404)

    qs = SyhSchedule.objects.filter(user=user).select_related("course")
    if semester:
        qs = qs.filter(semester=semester)

    items = [_course_payload(s) for s in qs.order_by("course__week_day", "course__time_slot")]
    return JsonResponse({
        "username": user.username,
        "semester": semester or None,
        "count": len(items),
        "courses": items,
    })


# ═══════════════════════════════════════
# 写：导入课程
# ═══════════════════════════════════════

def _validate_course(item: dict) -> str | None:
    """返回错误说明；通过则返回 None"""
    if not isinstance(item, dict):
        return "课程项不是对象"

    name = str(item.get("course_name") or "").strip()
    if not name:
        return "course_name 不能为空"

    slot = str(item.get("time_slot") or "").strip()
    if not TIME_SLOT_RE.match(slot):
        return f"time_slot 格式非法：{slot!r}（应形如 1-2节）"

    try:
        week_day = int(item.get("week_day"))
    except (TypeError, ValueError):
        return "week_day 必须是整数"
    if not 1 <= week_day <= 7:
        return f"week_day 超出 1..7：{week_day}"

    try:
        start_week = int(item.get("start_week", 1))
        end_week = int(item.get("end_week", 16))
    except (TypeError, ValueError):
        return "start_week / end_week 必须是整数"
    if not 1 <= start_week <= end_week <= MAX_WEEKS:
        return f"周次区间非法：{start_week}..{end_week}（应在 1..{MAX_WEEKS} 且起 <= 止）"

    try:
        credits = int(item.get("credits", 2))
    except (TypeError, ValueError):
        return "credits 必须是整数"
    if credits < 0:
        return f"credits 不能为负：{credits}"

    # ── 周次规则与课程代码（2026-09-18 新增字段）──
    parity = str(item.get("week_parity") or "all").strip()
    if parity not in ("all", "odd", "even"):
        return f"week_parity 非法：{parity!r}（应为 all/odd/even）"

    code = str(item.get("course_code") or "").strip()
    if len(code) > 30:
        return f"course_code 过长：{len(code)} 字符（上限 30）"

    week_text = str(item.get("week_text") or "").strip()
    if len(week_text) > 50:
        return f"week_text 过长：{len(week_text)} 字符（上限 50）"
    if any(ch in week_text for ch in "\r\n\t"):
        return "week_text 不能含换行或制表符"
    # 注意：week_text 的**解析**（单双周 / 跳周 → 实际周集合）由智能体侧的
    # src/scheduling/slots.py 负责，桥接只做长度与字符集约束，不重复实现解析算法
    # —— 与「算法只在智能体侧实现一次」的既有约定一致。

    # ── 解析结果字段（智能体算好写入，本系统只读）──
    # 校验只做「数字与逗号」+ 长度，不校验语义（不检查周次是否在 1-25、节次是否在 1-12），
    # 因为那属于解析语义，仍归智能体侧。
    for key, limit in (("weeks_csv", 120), ("periods_csv", 60)):
        value = str(item.get(key) or "").strip()
        if len(value) > limit:
            return f"{key} 过长：{len(value)} 字符（上限 {limit}）"
        if value and any(ch not in "0123456789, " for ch in value):
            return f"{key} 只允许数字与逗号：{value!r}"

    return None


@csrf_exempt
@require_http_methods(["POST"])
@require_token
def import_courses(request):
    data = _body(request)
    username = str(data.get("username") or "").strip()
    semester = str(data.get("semester") or "").strip()
    raw_courses = data.get("courses")

    if not isinstance(raw_courses, list) or not raw_courses:
        return _err("bad_request", "courses 必须是非空数组")
    if not _semester_valid(semester):
        return _err("bad_semester", f"学期格式非法：{semester!r}（应为 YYYY-YYYY-N）")

    user = _resolve_user(username)
    if user is None:
        return _err("user_not_found", f"用户不存在：{username!r}", 404)

    created_courses = reused_courses = created_schedules = 0
    existing_schedules = 0
    backfilled = 0
    week_fallback = 0
    errors: list[dict] = []
    imported: list[dict] = []

    for idx, item in enumerate(raw_courses):
        problem = _validate_course(item)
        if problem:
            errors.append({"index": idx, "reason": problem})
            continue

        name = str(item["course_name"]).strip()
        slot = str(item["time_slot"]).strip()
        week_day = int(item["week_day"])
        start_week = int(item.get("start_week", 1))
        end_week = int(item.get("end_week", 16))
        credits = int(item.get("credits", 2))
        week_parity = str(item.get("week_parity") or "all").strip()
        week_text = str(item.get("week_text") or "").strip()
        course_code = str(item.get("course_code") or "").strip()
        weeks_csv = str(item.get("weeks_csv") or "").strip()
        periods_csv = str(item.get("periods_csv") or "").strip()

        with transaction.atomic():
            # 复用同一门课（同校同课程通常已被他人创建）；无唯一约束，故按业务字段匹配。
            #
            # **week_text 参与匹配**：同一门课同一时段若周次规则不同（如「周一1-2节 单周」
            # 与「周一1-2节 每周」），那确实是**两条不同的上课时段记录**，不能合并。
            course = SyhCourse.objects.filter(
                course_name=name, week_day=week_day, time_slot=slot,
                start_week=start_week, end_week=end_week, semester=semester,
                week_text=week_text,
            ).first()

            # 调用方**没给周次原文**时，把「空 week_text」理解为「未指定」而不是「空规则」：
            # 同一门课同一时段同一周次区间若已存在（可能带 week_text），复用并回填空字段，
            # 而不是新建一条近重复记录。
            #
            # 2026-09-18 实测教训：回放类调用方（e2e、自检）常只带 8 个基础字段，
            # 于是库里带 week_text 的 15 条被各复制一份（15 → 30）。修调用方治标，
            # 这里加兜底才治本 —— 让「数据不全」不再等于「数据被复制」。
            # 注意：调用方**给了** week_text 且与库内不同时，仍然照旧新建（那是真不同的规则）。
            if course is None and not week_text:
                course = (
                    SyhCourse.objects
                    .filter(course_name=name, week_day=week_day, time_slot=slot,
                            start_week=start_week, end_week=end_week, semester=semester)
                    .order_by("course_id")
                    .first()
                )
                if course is not None:
                    week_fallback += 1

            if course is None:
                course = SyhCourse.objects.create(
                    course_name=name,
                    course_code=course_code,
                    teacher=str(item.get("teacher") or "").strip(),
                    classroom=str(item.get("classroom") or "").strip(),
                    time_slot=slot,
                    week_day=week_day,
                    start_week=start_week,
                    end_week=end_week,
                    week_parity=week_parity,
                    week_text=week_text,
                    weeks_csv=weeks_csv,
                    periods_csv=periods_csv,
                    semester=semester,
                    credits=credits,
                    is_public=True,
                    created_by=user,
                )
                created_courses += 1
            else:
                # 空值回填：老记录缺解析结果时，重导一次即自愈。
                # 刻意**只填空值、不覆盖已有值** —— 避免调用方用它不该改的数据覆盖库里的真值。
                filled = []
                for field, value in (("course_code", course_code),
                                     ("weeks_csv", weeks_csv),
                                     ("periods_csv", periods_csv)):
                    if value and not getattr(course, field):
                        setattr(course, field, value)
                        filled.append(field)
                if filled:
                    course.save(update_fields=filled)
                    backfilled += 1
                reused_courses += 1

            try:
                schedule, created = SyhSchedule.objects.get_or_create(
                    user=user, course=course, semester=semester
                )
            except IntegrityError:
                # 并发下唯一键兜底：视为已存在
                schedule, created = SyhSchedule.objects.get(user=user, course=course,
                                                            semester=semester), False
            if created:
                created_schedules += 1
            else:
                existing_schedules += 1

        imported.append(_course_payload(schedule))

    return JsonResponse({
        # 批次语义：HTTP 一律 200，调用方必须读 ok 与 errors 判定结果
        "ok": not errors,
        "username": user.username,
        "semester": semester,
        "received": len(raw_courses),
        "created_courses": created_courses,
        "reused_courses": reused_courses,
        # 复用记录中被回填空字段的条数（老记录缺解析结果时，重导即自愈）
        "backfilled": backfilled,
        # 调用方未给 week_text、按「未指定」复用而非新建的条数（防近重复的兜底命中数）
        "week_fallback": week_fallback,
        "created_schedules": created_schedules,
        "already_present": existing_schedules,
        "errors": errors,
        "courses": imported,
    })


@csrf_exempt
@require_http_methods(["POST"])
@require_token
def create_courses(request):
    """一键建课（P3-5e，2026-09-20）：把学习通课程加成课表里的**空白课程卡**。

    与 ``import`` 的分工：

    * ``import`` 导入的是**排课** —— 有节次与星期，要落到周视图的格子里，
      因此 ``time_slot`` / ``week_day`` 必填。
    * 这里建的是**还没排时间的课程** —— 学生知道这学期要上这门课，
      但时间还没定（教务还没出，或还没去查），先要一张卡。

    所以本端点**刻意不接收也不要求**节次与星期：``week_day`` 留 NULL、
    ``time_slot`` 留空串。周视图会忽略这类记录（``schedule_list`` 把它们
    分流到「待排课」区块），**不编造占位时段** —— 那是假信息，
    会让课表看起来像已经安排好，而学生其实还没决定什么时候上。

    幂等：同一学期内、同名且**无时间**的课程已存在时复用，不重复建。
    """
    data = _body(request)
    username = str(data.get("username") or "").strip()
    semester = str(data.get("semester") or "").strip()
    raw_courses = data.get("courses")

    if not isinstance(raw_courses, list) or not raw_courses:
        return _err("bad_payload", "courses 必须是非空数组")

    user = _resolve_user(username)
    if user is None:
        return _err("user_not_found", f"用户不存在：{username!r}", 404)

    if not _semester_valid(semester):
        return _err("bad_semester", f"学期格式不合法：{semester!r}（应为 YYYY-YYYY-N）")

    errors: list[dict] = []
    imported: list[dict] = []
    created_courses = reused_courses = created_schedules = existing_schedules = 0

    for idx, item in enumerate(raw_courses):
        if not isinstance(item, dict):
            errors.append({"index": idx, "reason": "课程项不是对象"})
            continue

        name = str(item.get("course_name") or "").strip()
        if not name:
            errors.append({"index": idx, "reason": "course_name 不能为空"})
            continue
        if len(name) > 100:
            errors.append({"index": idx,
                           "reason": f"course_name 过长：{len(name)} 字符（上限 100）"})
            continue

        teacher = str(item.get("teacher") or "").strip()[:50]
        try:
            credits = int(item.get("credits")) if item.get("credits") is not None else 2
        except (TypeError, ValueError):
            credits = 2

        with transaction.atomic():
            course = (
                SyhCourse.objects
                .filter(course_name=name, semester=semester, week_day__isnull=True)
                .order_by("course_id")
                .first()
            )
            if course is None:
                course = SyhCourse.objects.create(
                    course_name=name,
                    course_code="",
                    teacher=teacher,
                    classroom="",
                    time_slot="",
                    week_day=None,          # 关键：留空 → 周视图忽略、进「待排课」
                    start_week=1,
                    end_week=16,
                    week_parity="all",
                    week_text="",
                    weeks_csv="",
                    periods_csv="",
                    semester=semester,
                    credits=credits,
                    is_public=True,
                    created_by=user,
                )
                created_courses += 1
            else:
                # 复用已有空白卡；教师名先前缺、这次学习通给了就补上
                if teacher and not (course.teacher or "").strip():
                    course.teacher = teacher
                    course.save(update_fields=["teacher"])
                reused_courses += 1

            schedule, created = SyhSchedule.objects.get_or_create(
                user=user, course=course, semester=semester,
            )
            if created:
                created_schedules += 1
            else:
                existing_schedules += 1

        imported.append(_course_payload(schedule))

    return JsonResponse({
        # 批次语义：HTTP 一律 200，调用方必须读 ok 与 errors 判定结果
        "ok": not errors,
        "username": user.username,
        "semester": semester,
        "received": len(raw_courses),
        "created_courses": created_courses,
        "reused_courses": reused_courses,
        "created_schedules": created_schedules,
        "already_present": existing_schedules,
        "errors": errors,
        "courses": imported,
    })


# ═══════════════════════════════════════════════════════════════
# 学习方案「填入课表」（2026-10-15）
# ═══════════════════════════════════════════════════════════════
#
# 为什么复用 SyhCourse 而不是另建一张表：周视图本来就是按 course 的
# week_day / time_slot / 周次规则占格的，学习块以 kind='study' 落进这张表后，
# **周视图一行模板都不用改**就能把它渲染出来。另建表则要同时改查询与模板，
# 风险与工作量都大一个量级。
#
# 回滚靠 source_ref（= 学习目标名）：同一目标重填 = 先清后写，
# 撤销 = 只清。**没有 source_ref 就删不动** —— 这是刻意的，
# 免得误删教务课程（教务课程 kind='course'，永远不在删除范围内）。

KIND_STUDY = "study"


def _validate_block(item) -> str:
    """返回错误原因，合法返回空串。"""
    if not isinstance(item, dict):
        return "条目不是对象"
    if not str(item.get("title") or "").strip():
        return "缺少 title"
    week_day = item.get("week_day")
    try:
        week_day = int(week_day)
    except (TypeError, ValueError):
        return "week_day 缺失或非整数"
    if not 1 <= week_day <= 7:
        return f"week_day 越界：{week_day}（应 1..7）"
    slot = str(item.get("time_slot") or "").strip()
    if not TIME_SLOT_RE.match(slot):
        return f"time_slot 格式非法：{slot!r}（应如 1-2节）"
    try:
        start_week = int(item.get("start_week", 1))
        end_week = int(item.get("end_week", start_week))
    except (TypeError, ValueError):
        return "周次非整数"
    if not (1 <= start_week <= end_week <= MAX_WEEKS):
        return f"周次区间非法：{start_week}-{end_week}（应 1..{MAX_WEEKS}）"
    # periods_csv / weeks_csv 是**智能体侧算好带过来的解析结果**（节次解析只在那边实现一次）。
    # 缺了就一定定位不到格子 —— 宁可在这里拒绝，也不要写进库变成"看不见的课"。
    if not str(item.get("periods_csv") or "").strip():
        return "缺少 periods_csv（节次解析结果）；学习块是单节，原文对不上周视图的档位"
    return ""


@csrf_exempt
@require_http_methods(["POST"])
@require_token
def study_blocks_create(request):
    """把学习方案排出的格子写进课表（按目标**先清后写**，故可重复执行）。"""
    data = _body(request)
    username = str(data.get("username") or "").strip()
    semester = str(data.get("semester") or "").strip()
    goal = str(data.get("goal") or "").strip()
    raw_blocks = data.get("blocks")

    if not isinstance(raw_blocks, list):
        return _err("bad_request", "blocks 必须是数组")
    if not goal:
        return _err("bad_request", "goal 不能为空（回滚要靠它）")
    if not _semester_valid(semester):
        return _err("bad_semester", f"学期格式非法：{semester!r}（应为 YYYY-YYYY-N）")

    user = _resolve_user(username)
    if user is None:
        return _err("user_not_found", f"用户不存在：{username!r}", 404)

    errors: list[dict] = []
    valid: list[dict] = []
    for idx, item in enumerate(raw_blocks):
        problem = _validate_block(item)
        if problem:
            errors.append({"index": idx, "reason": problem})
            continue
        valid.append(item)

    # 先清：同一目标重填不留旧块（幂等）
    old_qs = SyhCourse.objects.filter(
        kind=KIND_STUDY, source_ref=goal,
        schedules__user=user, schedules__semester=semester,
    )
    cleared = old_qs.count()
    old_qs.delete()

    written: list[dict] = []
    with transaction.atomic():
        for item in valid:
            title = str(item["title"]).strip()[:100]
            week_day = int(item["week_day"])
            start_week = int(item.get("start_week", 1))
            end_week = int(item.get("end_week", start_week))
            slot = str(item["time_slot"]).strip()
            course = SyhCourse.objects.create(
                course_name=title,
                course_code=str(item.get("node_id") or "")[:30],
                teacher="", classroom="",
                time_slot=slot, week_day=week_day,
                start_week=start_week, end_week=end_week,
                week_parity="all",
                week_text=f"{start_week}-{end_week}",
                # ⚠️ 解析结果必须存进来，否则周视图定位不到格子：
                # 学习块的 time_slot 是单节（如「3节」），而周视图的档位是
                # 「1-2节 / 3-4节 / …」—— 原文对不上任何一档，只能靠 periods_csv。
                # 2026-10-15 漏存过一次，54 个块全落进"无法在周视图中定位"告警里。
                periods_csv=str(item.get("periods_csv") or ""),
                weeks_csv=str(item.get("weeks_csv") or ""),
                semester=semester,
                kind=KIND_STUDY, source_ref=goal,
                # created_by 是 NOT NULL —— 不传就 IntegrityError（实测踩过）。
                # 学习块的"创建人"就是它写入的那位学生。
                created_by=user,
            )
            SyhSchedule.objects.get_or_create(
                user=user, course=course, semester=semester
            )
            written.append({
                "title": title,
                "node_id": course.course_code,
                "week_day": week_day,
                "time_slot": slot,
                "start_week": start_week,
                "end_week": end_week,
            })

    return JsonResponse({
        "ok": not errors,
        "username": user.username,
        "semester": semester,
        "goal": goal,
        "received": len(raw_blocks),
        "cleared_before_write": cleared,
        "written": len(written),
        "errors": errors,
        "blocks": written,
    })


@csrf_exempt
@require_http_methods(["POST"])
@require_token
def study_blocks_clear(request):
    """撤销填入：只删 kind='study' 且 source_ref=goal 的块。

    **教务课程（kind='course'）永远不在删除范围内** —— 这是刻意的边界，
    撤销再怎么误操作也删不掉真实课程。
    """
    data = _body(request)
    username = str(data.get("username") or "").strip()
    semester = str(data.get("semester") or "").strip()
    goal = str(data.get("goal") or "").strip()

    if not goal:
        return _err("bad_request", "goal 不能为空")
    if not _semester_valid(semester):
        return _err("bad_semester", f"学期格式非法：{semester!r}（应为 YYYY-YYYY-N）")

    user = _resolve_user(username)
    if user is None:
        return _err("user_not_found", f"用户不存在：{username!r}", 404)

    qs = SyhCourse.objects.filter(
        kind=KIND_STUDY, source_ref=goal,
        schedules__user=user, schedules__semester=semester,
    )
    deleted = qs.count()
    qs.delete()

    return JsonResponse({
        "ok": True,
        "username": user.username,
        "semester": semester,
        "goal": goal,
        "deleted": deleted,
    })
