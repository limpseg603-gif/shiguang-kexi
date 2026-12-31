from datetime import date

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login as auth_login, logout as auth_logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.db.models import Q, Count
from .forms import RegisterForm, LoginForm, CourseForm, NoteForm
from .models import SyhUser, SyhCourse, SyhSchedule, SyhNote, SyhChatRoom, SyhChatMessage


def index(request):
    """首页 - 展示公开课程、笔记、积分排行"""
    public_courses = SyhCourse.objects.filter(is_public=True).order_by('week_day', 'time_slot')[:6]
    public_notes = SyhNote.objects.filter(is_shared=True).select_related('user', 'course').order_by('-updated_at')[:4]
    top_users = SyhUser.objects.order_by('-points')[:5]
    stats = {
        'course_count': SyhCourse.objects.count(),
        'user_count': SyhUser.objects.count(),
        'note_count': SyhNote.objects.filter(is_shared=True).count(),
    }
    return render(request, 'schedule_app/index.html', {
        'public_courses': public_courses,
        'public_notes': public_notes,
        'top_users': top_users,
        'stats': stats,
    })


def register_view(request):
    """用户注册"""
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.set_password(form.cleaned_data['password'])
            # 邮箱是原版注册页的既有字段（2026-10-26 对齐公网原版），可选填
            user.email = form.cleaned_data.get('email') or ''
            user.save()
            SyhUser.objects.create(
                user=user,
                nickname=form.cleaned_data['nickname'],
                role='student'
            )
            auth_login(request, user)
            messages.success(request, f'注册成功，欢迎 {form.cleaned_data["nickname"]}！')
            return redirect('index')
    else:
        form = RegisterForm()
    return render(request, 'schedule_app/register.html', {'form': form})


def login_view(request):
    """用户登录"""
    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            username = form.cleaned_data['username']
            password = form.cleaned_data['password']
            user = authenticate(request, username=username, password=password)
            if user is not None:
                auth_login(request, user)
                messages.success(request, f'欢迎回来，{username}！')
                next_url = request.GET.get('next', 'index')
                return redirect(next_url)
            else:
                messages.error(request, '用户名或密码错误')
    else:
        form = LoginForm()
    return render(request, 'schedule_app/login.html', {'form': form})


def logout_view(request):
    """用户登出"""
    auth_logout(request)
    messages.info(request, '已退出登录')
    return redirect('index')


# ==================== 课程管理 ====================

def course_list(request):
    """课程列表与搜索"""
    query = request.GET.get('q', '')
    semester = request.GET.get('semester', '')
    courses = SyhCourse.objects.all()
    if query:
        courses = courses.filter(course_name__icontains=query)
    if semester:
        courses = courses.filter(semester=semester)
    semesters = SyhCourse.objects.values_list('semester', flat=True).distinct().order_by('-semester')
    context = {
        'courses': courses,
        'query': query,
        'semester': semester,
        'semesters': semesters,
    }
    return render(request, 'schedule_app/course_list.html', context)


@login_required
def course_add(request):
    """添加课程"""
    if request.method == 'POST':
        form = CourseForm(request.POST)
        if form.is_valid():
            course = form.save(commit=False)
            course.created_by = request.user
            course.save()
            messages.success(request, f'课程 "{course.course_name}" 添加成功！')
            return redirect('course_list')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
    else:
        form = CourseForm()

    weekdays = [(1, '周一'), (2, '周二'), (3, '周三'), (4, '周四'),
                 (5, '周五'), (6, '周六'), (7, '周日')]

    # 生成学期选项：当前学年范围，每学年3个学期
    from datetime import datetime
    current_year = datetime.now().year
    current_month = datetime.now().month
    if current_month >= 9:
        base_year = current_year
    else:
        base_year = current_year - 1
    SCHOOL_TERMS = [
        ('-1', '上学期（秋季）'),
        ('-2', '下学期（春季）'),
        ('-3', '暑期学期'),
    ]
    semesters = []
    for offset in range(-1, 2):  # 上一学年 ~ 下一学年
        y1 = base_year + offset
        y2 = y1 + 1
        for suffix, label in SCHOOL_TERMS:
            semesters.append((f'{y1}-{y2}{suffix}', f'{y1}-{y2} {label}'))

    return render(request, 'schedule_app/course_add.html', {
        'weekdays': weekdays,
        'form': form,
        'semesters': semesters,
    })


@login_required
def course_edit(request, course_id):
    """编辑课程"""
    course = get_object_or_404(SyhCourse, course_id=course_id)

    if request.method == 'POST':
        course.course_name = request.POST.get('course_name', course.course_name).strip()
        course.teacher = request.POST.get('teacher', course.teacher).strip()
        course.classroom = request.POST.get('classroom', course.classroom).strip()
        course.time_slot = request.POST.get('time_slot', course.time_slot).strip()
        course.week_day = int(request.POST.get('week_day', course.week_day))
        course.start_week = int(request.POST.get('start_week', course.start_week))
        course.end_week = int(request.POST.get('end_week', course.end_week))
        course.semester = request.POST.get('semester', course.semester).strip()
        course.credits = int(request.POST.get('credits', course.credits))
        course.description = request.POST.get('description', course.description).strip()
        course.is_public = request.POST.get('is_public') == 'on'
        course.save()
        messages.success(request, f'课程 "{course.course_name}" 更新成功！')
        return redirect('course_list')

    weekdays = [(1, '周一'), (2, '周二'), (3, '周三'), (4, '周四'),
                 (5, '周五'), (6, '周六'), (7, '周日')]

    # 生成学期选项（每学年3个学期）
    from datetime import datetime
    current_year = datetime.now().year
    current_month = datetime.now().month
    base_year = current_year if current_month >= 9 else current_year - 1
    SCHOOL_TERMS = [
        ('-1', '上学期（秋季）'),
        ('-2', '下学期（春季）'),
        ('-3', '暑期学期'),
    ]
    semesters = []
    for offset in range(-1, 2):
        y1 = base_year + offset
        y2 = y1 + 1
        for suffix, label in SCHOOL_TERMS:
            semesters.append((f'{y1}-{y2}{suffix}', f'{y1}-{y2} {label}'))

    return render(request, 'schedule_app/course_edit.html', {
        'course': course,
        'weekdays': weekdays,
        'semesters': semesters,
    })


@login_required
def course_delete(request, course_id=None):
    """删除无人选修的课程（使用关系代数差运算）"""
    if request.method == 'POST':
        unused_courses = SyhCourse.objects.exclude(
            course_id__in=SyhCourse.objects.filter(
                schedules__isnull=False
            ).values('course_id')
        )
        count = unused_courses.count()
        unused_courses.delete()
        messages.success(request, f'已删除 {count} 门无人选修的课程')
        return redirect('course_list')

    unused_courses = SyhCourse.objects.exclude(
        course_id__in=SyhCourse.objects.filter(
            schedules__isnull=False
        ).values('course_id')
    )
    return render(request, 'schedule_app/course_delete.html', {
        'unused_courses': unused_courses,
    })


@login_required
def course_delete_single(request, course_id):
    """删除单个课程"""
    course = get_object_or_404(SyhCourse, course_id=course_id)
    if request.method == 'POST':
        name = course.course_name
        course.delete()
        messages.success(request, f'课程 "{name}" 已删除')
        return redirect('course_list')
    return render(request, 'schedule_app/course_delete_confirm.html', {'course': course})


# ==================== 课表管理 ====================

WEEKDAY_NAMES = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日']

#: 周视图的行定义。每行**显式给出它包含的节次序号**，而不是去解析 '1-2节' ——
#: 节次解析只在智能体侧实现一次（见 models.SyhCourse 的注释与
#: src/scheduling/slots.py 的 parse_periods）。这里只是把结果写成常量。
SLOT_ROWS = (
    ('1-2节', (1, 2)),
    ('3-4节', (3, 4)),
    ('5-6节', (5, 6)),
    ('7-8节', (7, 8)),
    ('9-10节', (9, 10)),
    ('11-12节', (11, 12)),
)
TIME_SLOTS = [label for label, _ in SLOT_ROWS]
TOTAL_PERIODS = max(p for _, periods in SLOT_ROWS for p in periods)
MAX_WEEKS = 30


def _row_index_for(course):
    """该课程应显示在第几行；返回 None 表示无法定位。

    取**第一个有交集的行的下标** —— 跨多档的课（如「1-4 节」）只显示一次，
    卡片上仍保留 ``time_slot`` 原文，所以信息不丢。
    2026-09-18 之前是按 ``course.time_slot == 行标签`` 精确匹配，导致
    「统计分析基础（周三 1-4 节）」这类跨档课**在课表页上直接消失**。
    """
    periods = set(course.period_numbers)
    if periods:
        for idx, (_, row_periods) in enumerate(SLOT_ROWS):
            if periods & set(row_periods):
                return idx
        return None
    # 回落：无解析结果的老记录，仍按原文精确匹配
    for idx, (label, _) in enumerate(SLOT_ROWS):
        if course.time_slot == label:
            return idx
    return None


@login_required
def schedule_list(request):
    """查看个人课表（横排周视图）—— 按学期筛选 + 按周查看（含单双周）"""
    # 获取用户所有选课记录中的学期列表
    user_semesters = SyhSchedule.objects.filter(
        user=request.user
    ).values_list('semester', flat=True).distinct().order_by('-semester')

    semester_list = list(user_semesters)

    # 当前选择的学期，默认最新学期
    current_semester = request.GET.get('semester', '')
    if not current_semester and semester_list:
        current_semester = semester_list[0]

    # 按学期筛选课表
    schedules = SyhSchedule.objects.filter(
        user=request.user,
    ).select_related('course')
    if current_semester:
        schedules = schedules.filter(semester=current_semester)
    all_courses = list(schedules.order_by('course__week_day', 'course__time_slot'))

    # ── 「待排课」与「已排课」分流（P3-5e 一键建课，2026-09-20）──
    # 一键建课产生的记录**只有课程名、没有时间**（time_slot='' / week_day=None）。
    # 它们不能进周视图，两个原因：
    #   ① 下面组格是 `cells[week_day - 1]`，None 会直接抛 TypeError；
    #   ② 就算给它塞一个占位时段，那也是**假信息** —— 学生还没决定什么时候上。
    # 所以单独列出，在页面「待排课」区块展示，等他补上时间后自然回到周视图。
    pending_courses = [
        s for s in all_courses
        if s.course.week_day is None or not (s.course.time_slot or '').strip()
    ]
    # 用「已排课」覆盖 all_courses，下游的周次计算 / 周次下拉 / 单双周计数
    # 就全部只看到有时间的课，不需要逐处再加过滤（少改一处就少一个漏改的机会）。
    all_courses = [
        s for s in all_courses
        if s.course.week_day is not None and (s.course.time_slot or '').strip()
    ]

    # ── 周次：0 表示「全部周次」（不按周筛选，等同改造前的行为）──
    week_raw = (request.GET.get('week') or '').strip()
    week = int(week_raw) if week_raw.isdigit() else 0
    if not 1 <= week <= MAX_WEEKS:
        week = 0

    # 该周实际要上的课。判定用的 occurs_in_week() 只读智能体写好的解析结果，
    # 本系统不重复实现周次解析规则。
    courses = (
        [s for s in all_courses if s.course.occurs_in_week(week)] if week else all_courses
    )

    # ── 组周视图：行 = 节次档，列 = 星期 ──
    # cells 做成「按天展开的列表」而不是二维数组：Django 模板无法按变量取下标，
    # 模板里多一层索引写法会很难读。
    rows = [
        {'label': label, 'cells': [{'day': d, 'items': []} for d in range(1, 8)]}
        for label, _ in SLOT_ROWS
    ]
    undisplayed = []
    for s in courses:
        idx = _row_index_for(s.course)
        if idx is None:
            undisplayed.append(s)
            continue
        rows[idx]['cells'][s.course.week_day - 1]['items'].append(s)

    # ── 每日占用（页头的分布条，2026-11-03）──
    # 口径是「已占用的节次数」而不是「课程条数」：一门课占 2 节，条就该是 2。
    # 这与下方格子的实际占用一致，页头的条和格子不会互相打脸。
    occupied_by_day: dict[int, set[int]] = {}
    for s in courses:
        occupied_by_day.setdefault(s.course.week_day, set()).update(s.course.period_numbers)
    day_load = [
        {
            'day': d,
            'short': WEEKDAY_NAMES[d][1:],      # 周一 → 一
            'periods': len(occupied_by_day.get(d, set())),
            'pct': round(len(occupied_by_day.get(d, set())) / TOTAL_PERIODS * 100),
        }
        for d in range(1, 8)
    ]
    # 有课的格子数（行 × 天了里非空的格）——「整学期视图」下也能给一个诚实的规模数
    filled_cells = sum(
        1 for row in rows for cell in row['cells'] if cell['items']
    )
    # 空闲节数只在**按周查看**时成立：整学期视图是多周叠加，减出来的数没有意义
    free_total = 7 * TOTAL_PERIODS - sum(item['periods'] for item in day_load) if week else None

    # ── 每日空闲节数：只在按周查看时才有意义（否则是整学期叠加）──
    free_by_day = None
    if week:
        free_by_day = [
            {'day': d, 'name': WEEKDAY_NAMES[d], 'free': TOTAL_PERIODS - len(occupied_by_day.get(d, set()))}
            for d in range(1, 8)
        ]

    # ── 周次下拉：标出单/双与「该周有没有课」──
    longest = max([s.course.end_week for s in all_courses] + [16])
    total_weeks = min(max(longest, 16), MAX_WEEKS)
    week_options = [
        {
            'value': w,
            'parity': '单' if w % 2 else '双',
            'has_courses': any(s.course.occurs_in_week(w) for s in all_courses),
            'selected': w == week,
        }
        for w in range(1, total_weeks + 1)
    ]

    # 单/双周课程数（用于页头说明，让「为什么这周少了几门」有据可查）
    parity_count = sum(1 for s in all_courses if s.course.parity_label)

    return render(request, 'schedule_app/schedule_list.html', {
        'rows': rows,
        'weekdays': range(1, 8),
        'weekday_names': WEEKDAY_NAMES,
        # 表头用 (序号, 名称) 成对给出：Django 模板不能按变量取下标，
        # 传 list 的话模板里只能硬写「周一…周日」，加不进 is-today 判断。
        'weekday_pairs': [(d, WEEKDAY_NAMES[d]) for d in range(1, 8)],
        # 今天是星期几（1=周一 … 7=周日）。周视图据此高亮整列 —— 模板里
        # 不做日期推导，只消费这一个值，避免"模板里算日期"这种没法测的写法。
        'today_weekday': date.today().isoweekday(),
        'week': week,
        'week_options': week_options,
        'total_weeks': total_weeks,
        'free_by_day': free_by_day,
        'total_periods': TOTAL_PERIODS,
        'day_load': day_load,
        'filled_cells': filled_cells,
        'free_total': free_total,
        'undisplayed': undisplayed,
        'pending_courses': pending_courses,
        'semester_list': semester_list,
        'current_semester': current_semester,
        'course_count_semester': len(all_courses),
        'course_count_week': len(courses),
        'parity_count': parity_count,
    })



@login_required
def schedule_add(request, course_id):
    """将课程加入个人课表 - 含冲突检测"""
    course = get_object_or_404(SyhCourse, course_id=course_id)

    conflicts = SyhSchedule.objects.filter(
        user=request.user,
        course__week_day=course.week_day,
        course__time_slot=course.time_slot,
        course__semester=course.semester,
    ).select_related('course')

    if request.method == 'POST':
        try:
            SyhSchedule.objects.create(
                user=request.user,
                course=course,
                semester=course.semester
            )
            messages.success(request, f'已将 "{course.course_name}" 加入课表！')
            return redirect('schedule_list')
        except IntegrityError:
            messages.warning(request, f'你已选过 "{course.course_name}"，无需重复添加')
            return redirect('schedule_list')

    return render(request, 'schedule_app/schedule_add.html', {
        'course': course,
        'conflicts': conflicts,
    })


@login_required
def schedule_remove(request, schedule_id):
    """从课表移除课程"""
    schedule = get_object_or_404(SyhSchedule, schedule_id=schedule_id, user=request.user)
    if request.method == 'POST':
        name = schedule.course.course_name
        schedule.delete()
        messages.success(request, f'已将 "{name}" 从课表中移除')
        return redirect('schedule_list')
    return render(request, 'schedule_app/schedule_remove.html', {'schedule': schedule})


@login_required
def division_query(request):
    """查询选修了某学期全部课程的学生（关系代数除运算）"""
    semester = request.GET.get('semester', '2025-2026-2')

    all_courses = SyhCourse.objects.filter(semester=semester)
    total = all_courses.count()

    if total > 0:
        students = User.objects.filter(
            schedules__course__semester=semester
        ).annotate(
            course_count=Count('schedules__course', filter=Q(schedules__course__semester=semester), distinct=True)
        ).filter(course_count__gte=total).distinct()
    else:
        students = User.objects.none()

    return render(request, 'schedule_app/division_query.html', {
        'students': students,
        'semester': semester,
        'total_courses': total,
        'all_courses': all_courses,
    })


# ==================== 笔记管理 + 积分 ====================

def note_public(request):
    """公开笔记浏览"""
    notes = SyhNote.objects.filter(is_shared=True).select_related('user', 'course').order_by('-updated_at')
    return render(request, 'schedule_app/note_public.html', {'notes': notes})


def note_detail(request, note_id):
    """笔记详情页"""
    note = get_object_or_404(SyhNote.objects.select_related('user', 'course'), note_id=note_id, is_shared=True)
    return render(request, 'schedule_app/note_detail.html', {'note': note})


@login_required
def note_list(request):
    """我的笔记列表"""
    notes = SyhNote.objects.filter(user=request.user).select_related('course').order_by('-updated_at')
    return render(request, 'schedule_app/note_list.html', {'notes': notes})


@login_required
def note_create(request):
    """创建笔记 - 积分+2，分享+3"""
    courses = SyhCourse.objects.all()
    if request.method == 'POST':
        form = NoteForm(request.POST)
        if form.is_valid():
            note = form.save(commit=False)
            note.user = request.user
            note.save()
            profile = request.user.syh_profile
            profile.points += 2
            if note.is_shared:
                profile.points += 3
            profile.save()
            pts_msg = f'(积分+2)' if not note.is_shared else f'(积分+5: 创建+2, 分享+3)'
            messages.success(request, f'笔记 "{note.title}" 创建成功！{pts_msg} 当前积分: {profile.points}')
            return redirect('note_list')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
    else:
        form = NoteForm()

    return render(request, 'schedule_app/note_create.html', {
        'courses': courses,
        'form': form,
    })


@login_required
def note_edit(request, note_id):
    """编辑笔记"""
    note = get_object_or_404(SyhNote, note_id=note_id, user=request.user)
    courses = SyhCourse.objects.all()
    old_shared = note.is_shared

    if request.method == 'POST':
        note.title = request.POST.get('title', note.title).strip()
        note.content = request.POST.get('content', note.content).strip()
        note.course_id = int(request.POST.get('course_id', note.course_id))
        new_shared = request.POST.get('is_shared') == 'on'

        # 积分：切换到分享时+3
        if not old_shared and new_shared:
            profile = request.user.syh_profile
            profile.points += 3
            profile.save()
            messages.info(request, f'分享笔记额外获得 3 积分！当前积分: {profile.points}')

        note.is_shared = new_shared
        note.save()
        messages.success(request, f'笔记 "{note.title}" 已更新')
        return redirect('note_list')

    return render(request, 'schedule_app/note_edit.html', {'note': note, 'courses': courses})


@login_required
def note_delete(request, note_id):
    """删除笔记"""
    note = get_object_or_404(SyhNote, note_id=note_id, user=request.user)
    if request.method == 'POST':
        title = note.title
        note.delete()
        messages.success(request, f'笔记 "{title}" 已删除')
        return redirect('note_list')
    return render(request, 'schedule_app/note_delete.html', {'note': note})


# ==================== 聊天室 ====================

@login_required
def chat_lobby(request):
    """聊天室大厅 - 展示所有聊天室"""
    # 确保综合大厅存在
    general_room, _ = SyhChatRoom.objects.get_or_create(
        is_general=True,
        defaults={'name': '综合大厅'}
    )
    # 获取有笔记的课程聊天室
    course_rooms = SyhChatRoom.objects.filter(is_general=False).select_related('course').order_by('-created_at')
    return render(request, 'schedule_app/chat_lobby.html', {
        'general_room': general_room,
        'course_rooms': course_rooms,
    })


@login_required
def chat_room(request, room_id):
    """聊天室页面"""
    room = get_object_or_404(SyhChatRoom.objects.select_related('course'), room_id=room_id)

    # 获取最近消息数
    recent_count = SyhChatMessage.objects.filter(room=room).count()

    return render(request, 'schedule_app/chat_room.html', {
        'room': room,
        'recent_count': recent_count,
    })


@login_required
def chat_create_room(request):
    """为课程创建聊天室"""
    if request.method == 'POST':
        course_id = request.POST.get('course_id')
        course = get_object_or_404(SyhCourse, course_id=course_id)
        room, created = SyhChatRoom.objects.get_or_create(
            course=course,
            defaults={'name': f'{course.course_name} 讨论组'}
        )
        if created:
            messages.success(request, f'已为 "{course.course_name}" 创建聊天室')
        else:
            messages.info(request, f'"{course.course_name}" 聊天室已存在')
        return redirect('chat_lobby')

    courses = SyhCourse.objects.all()
    return render(request, 'schedule_app/chat_create_room.html', {'courses': courses})


# ==================== 管理员 ====================

def admin_required(view_func):
    """管理员权限装饰器"""
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        profile = request.user.syh_profile
        if profile.role != 'admin':
            messages.error(request, '需要管理员权限')
            return redirect('index')
        return view_func(request, *args, **kwargs)
    return wrapper


@admin_required
def admin_dashboard(request):
    """管理员面板"""
    stats = {
        'user_count': User.objects.count(),
        'course_count': SyhCourse.objects.count(),
        'schedule_count': SyhSchedule.objects.count(),
        'note_count': SyhNote.objects.count(),
        'shared_note_count': SyhNote.objects.filter(is_shared=True).count(),
        'chat_room_count': SyhChatRoom.objects.count(),
        'chat_msg_count': SyhChatMessage.objects.count(),
    }
    recent_users = SyhUser.objects.select_related('user').order_by('-created_at')[:8]
    recent_courses = SyhCourse.objects.select_related('created_by').order_by('-created_at')[:8]
    return render(request, 'schedule_app/admin_dashboard.html', {
        'stats': stats,
        'recent_users': recent_users,
        'recent_courses': recent_courses,
    })


@admin_required
def admin_user_list(request):
    """管理员查看用户列表"""
    users = SyhUser.objects.select_related('user').order_by('-created_at')
    return render(request, 'schedule_app/admin_user_list.html', {'users': users})


@admin_required
def admin_user_toggle_role(request, profile_id):
    """切换用户角色"""
    profile = get_object_or_404(SyhUser, profile_id=profile_id)
    if request.method == 'POST':
        profile.role = 'admin' if profile.role == 'student' else 'student'
        profile.save()
        messages.success(request, f'{profile.nickname} 角色已切换为 {profile.get_role_display()}')
    return redirect('admin_user_list')


@admin_required
def admin_user_reset_points(request, profile_id):
    """重置用户积分"""
    profile = get_object_or_404(SyhUser, profile_id=profile_id)
    if request.method == 'POST':
        profile.points = 0
        profile.save()
        messages.success(request, f'{profile.nickname} 积分已清零')
    return redirect('admin_user_list')


@admin_required
def admin_user_delete(request, profile_id):
    """删除用户"""
    profile = get_object_or_404(SyhUser, profile_id=profile_id)
    if request.method == 'POST':
        name = profile.nickname
        user = profile.user
        profile.delete()
        user.delete()
        messages.success(request, f'用户 {name} 已删除')
    return redirect('admin_user_list')
