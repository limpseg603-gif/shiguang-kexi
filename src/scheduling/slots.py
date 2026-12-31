"""节次解析、学期规范化与三维时间栅格。

设计取舍
--------
1. **节次是自由文本**。课表里 ``time_slot`` 存的是 ``"1-2节"``，无任何约束。
   这里做规范化：解析失败**不抛异常**，而是返回 None 并由调用方记入 ``unparsed``——
   一门课格式坏了，不应该让整张课表的排程崩掉。
2. **时间是三维的**：周次 × 星期 × 节次。一门课在 ``[start_week, end_week]`` 的
   每个星期的对应节次上都占用格子，所以必须逐周展开。这是"第 3 周才开始上"
   这类情况能被正确处理的前提。
3. **栅格只对单一学期构建**。真实数据里同一学生跨学期存在同格课程
   （如周一 1-2 节既有 2025-2026-2 的课又有 2026-2027-3 的课），
   混学期建格会造出假冲突。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

#: 一天的节次上限（用于界值校验与栅格默认尺寸）
MAX_PERIODS_PER_DAY = 12

#: 学期格式：YYYY-YYYY-N，N ∈ {1, 2, 3}（3 为夏季/短学期），且年份连续
_SEMESTER_RE = re.compile(r"^(\d{4})-(\d{4})-([123])$")

#: 节次里允许出现的分隔符：英文逗号、中文逗号、顿号
_SPLIT_RE = re.compile(r"[,，、]")

#: 单个节次片段：n 或 n-m
_RANGE_RE = re.compile(r"^(\d{1,2})(?:\s*[-–—~]\s*(\d{1,2}))?$")


# ═══════════════════════════════════════
# 学期
# ═══════════════════════════════════════

def normalize_semester(raw: str) -> Optional[str]:
    """把学期字符串规范化；不合法返回 None。

    接受前后空白与全角形式的连字符；要求年份连续（如 2025-2026-2）。
    """
    if raw is None:
        return None
    s = str(raw).strip().replace("－", "-").replace("—", "-").replace("–", "-")
    m = _SEMESTER_RE.match(s)
    if not m:
        return None
    y1, y2, term = m.groups()
    if int(y2) != int(y1) + 1:
        return None
    return f"{y1}-{y2}-{term}"


def is_valid_semester(raw: str) -> bool:
    return normalize_semester(raw) is not None


def semester_sort_key(semester: str) -> tuple[int, int]:
    """学期排序键 = (起始年份, 学期序号)；非法值统一排到最后"""
    n = normalize_semester(semester)
    if not n:
        return (0, 0)
    year, _, term = n.split("-")
    return (int(year), int(term))


def current_semester(today: "date | None" = None) -> str:
    """按日期推算**当前学期**，格式 ``YYYY-YYYY-N``（国内高校常见的春秋两学期制）。

    月份 → 学期：
      * 8–12 月 → 当年秋季，即 ``YYYY-(YYYY+1)-1``
      * 1–2 月  → 学年第二学期前段，仍属上一学年，即 ``(YYYY-1)-YYYY-2``
      * 3–7 月  → 春季学期，即 ``(YYYY-1)-YYYY-2``

    与 :func:`rank_semesters` 的取舍不同：``rank_semesters`` 是"排课表该排哪个学期"，
    取**课程数优先**（避免排出空课表）；本函数是"现在是什么学期"，用于**对齐基准**
    —— 对齐问的是"我这学期要上哪些课"，基准只能是当前学期，不能是课程最多的学期。
    """
    from datetime import date as _date

    d = today or _date.today()
    if d.month >= 8:
        return f"{d.year}-{d.year + 1}-1"
    if d.month <= 2:
        return f"{d.year - 1}-{d.year}-2"
    return f"{d.year - 1}-{d.year}-2"


def rank_semesters(courses: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """给课程数据里出现过的学期排序，供调用方选择"排哪个学期"。

    **排序依据是课程数优先、学期新旧次之**，而不是单纯取最新。
    原因是真实学期取值不可靠：本项目数据里出现过 ``2026-2027-3``（夏季学期编号
    在语法上合法，但只有 1 门课），而课程最丰富的 ``2025-2026-2`` 有 6 门。
    若按"最新"选，排出来的课表会是空的。

    调用方应优先显式指定学期；只有未指定时才用本函数的结果。
    """
    counts: dict[str, int] = {}
    raw_values: dict[str, str] = {}
    for item in courses:
        raw = str(item.get("semester") or "")
        key = normalize_semester(raw) or raw
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        raw_values.setdefault(key, raw)

    ranked = [
        {
            "semester": sem,
            "raw_value": raw_values[sem],
            "valid": is_valid_semester(sem),
            "course_count": n,
        }
        for sem, n in counts.items()
    ]
    ranked.sort(
        key=lambda r: (r["valid"], r["course_count"], *semester_sort_key(r["semester"])),
        reverse=True,
    )
    return ranked


# ═══════════════════════════════════════
# 周次
# ═══════════════════════════════════════
#
# 2026-09-18 补充。起因（涵尊的真实课表）：**同一门课一周多个时段，各时段的周次规则不同**，
# 例如「操作系统与计算机组成原理」周一 1-2 节是**单周**、周一 5-6 节与周二 1-2 节是每周。
# 所以时间占用的粒度必须是**时段**而不是课程 —— 每个时段自带周次规则。
#
# 表示法选了「**周集合**」：内部统一存"实际会上课的第几周"的集合，
# 单/双/全周、以及「1-8 周 + 10-16 周」这类跳周，都只是它的特例。
# 这样以后遇到新的周次写法不需要再改结构。
#
# 缺失周次规则的代价（用真实课表实测）：
#   占用格数 458 → 416（**42 格被误判为占用**，占栅格 3.1%）
#   单/双周课按 15 次计 → 实际各 8 次
#   单周课与双周课同格，冲突检测**误报 28 处**（实际应为 0，两者永不在同一周相遇）

#: 每周都上
PARITY_ALL = "all"
#: 仅单周（第 1、3、5… 周）
PARITY_ODD = "odd"
#: 仅双周（第 2、4、6… 周）
PARITY_EVEN = "even"

_PARITY_TOKENS = {
    PARITY_ODD: ("单", "odd"),
    PARITY_EVEN: ("双", "even"),
}

#: 周次片段：n 或 n-m
_WEEK_RANGE_RE = re.compile(r"^(\d{1,2})(?:\s*[-–—~]\s*(\d{1,2}))?$")


def parse_week_parity(raw: str) -> str:
    """把各种奇偶写法规范化为 ``all`` / ``odd`` / ``even``；认不出按 ``all``。

    接受 ``"单"`` / ``"单周"`` / ``"1-15单"`` / ``"odd"`` / ``"双"`` / ``"even"`` 等。
    """
    if raw is None:
        return PARITY_ALL
    s = str(raw).strip().lower()
    if not s:
        return PARITY_ALL
    for parity, tokens in _PARITY_TOKENS.items():
        if any(t in s for t in tokens):
            return parity
    return PARITY_ALL


def weeks_from_rule(
    start_week: int,
    end_week: int,
    parity: str = PARITY_ALL,
) -> list[int]:
    """由起止周 + 奇偶规则生成实际周集合（升序）。

    区间倒置返回空列表；奇偶规则不裁剪起止周本身
    （``1-15单`` 得到 1,3,5,…,15 共 8 周；``2-16双`` 得到 2,4,…,16 共 8 周）。
    """
    try:
        start, end = int(start_week), int(end_week)
    except (TypeError, ValueError):
        return []
    if start < 1 or end < start:
        return []
    weeks = list(range(start, end + 1))
    if parity == PARITY_ODD:
        return [w for w in weeks if w % 2 == 1]
    if parity == PARITY_EVEN:
        return [w for w in weeks if w % 2 == 0]
    return weeks


def parse_week_set(raw: str) -> Optional[list[int]]:
    """把教务系统里的周次原文解析为周集合（升序）；解析不出返回 None。

    支持实测与常见的写法：
      ``"1-16"`` / ``"1-15单"`` / ``"2-16双"`` / ``"1-8,10-16"`` / ``"1-8、10-16节"`` / ``"单周"``

    无法解析时**返回 None 而不猜** —— 周次搞错会直接算错空闲时间格，宁可让调用方
    走降级路径并如实上报。
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None

    parity = parse_week_parity(s)
    body = s
    for tokens in _PARITY_TOKENS.values():
        for t in tokens:
            body = body.replace(t, "")
    body = body.replace("周", "").replace("第", "").strip()
    if not body:
        return None

    weeks: set[int] = set()
    pieces = [p.strip() for p in re.split(r"[,，、;；/]", body) if p.strip()]
    if not pieces:
        return None
    for piece in pieces:
        m = _WEEK_RANGE_RE.match(piece)
        if not m:
            return None
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if not (1 <= a <= b):
            return None
        weeks.update(range(a, b + 1))

    if not weeks:
        return None
    if parity == PARITY_ODD:
        weeks = {w for w in weeks if w % 2 == 1}
    elif parity == PARITY_EVEN:
        weeks = {w for w in weeks if w % 2 == 0}
    return sorted(weeks) if weeks else None


# ═══════════════════════════════════════
# 节次
# ═══════════════════════════════════════

@dataclass(frozen=True)
class TimeSlot:
    """一个可用的节次区间，如 "1-2节" → (1, 2)"""

    raw: str
    start_period: int
    end_period: int

    @property
    def periods(self) -> list[int]:
        return list(range(self.start_period, self.end_period + 1))

    @property
    def length(self) -> int:
        return self.end_period - self.start_period + 1

    def __str__(self) -> str:  # pragma: no cover - 便于日志
        return f"{self.start_period}-{self.end_period}节"


def parse_periods(raw: str) -> Optional[list[int]]:
    """解析节次原文为节次列表；失败返回 None。

    支持 ``"1-2节"`` / ``"3节"`` / ``"第3节"`` / ``"1-2,5-6节"`` / ``"1-2、5-6"``。
    超出 ``1..MAX_PERIODS_PER_DAY`` 或区间倒置一律判为解析失败。
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None

    # 去掉结尾的「节」以及可选的「第」
    s = re.sub(r"节$", "", s).strip()
    s = re.sub(r"^第", "", s).strip()
    if not s:
        return None

    periods: list[int] = []
    for piece in _SPLIT_RE.split(s):
        piece = piece.strip()
        if not piece:
            return None
        m = _RANGE_RE.match(piece)
        if not m:
            return None
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if not (1 <= a <= b <= MAX_PERIODS_PER_DAY):
            return None
        periods.extend(range(a, b + 1))

    if not periods:
        return None
    # 去重并保持升序（"5-6,1-2" 这类乱序输入也给出稳定结果）
    return sorted(set(periods))


def parse_time_slot(raw: str) -> Optional[TimeSlot]:
    """解析为 TimeSlot（取最小/最大节次作为区间）；失败返回 None。

    注意：``"1-2,5-6节"`` 这类不连续写法会被折叠成 ``1-6`` 的跨度，
    仅用于展示。**占用判定必须用 :func:`parse_periods` 的精确节次列表**，
    否则会把中间的休息节也算成占用。
    """
    periods = parse_periods(raw)
    if not periods:
        return None
    return TimeSlot(raw=str(raw).strip(), start_period=periods[0], end_period=periods[-1])


# ═══════════════════════════════════════
# 课程占用
# ═══════════════════════════════════════

@dataclass
class CourseOccupancy:
    """**一个时段**在时间轴上的占用（已规范化）

    注意粒度是「时段」而不是「课程」：同一门课可以有多个 CourseOccupancy，
    **各自带自己的周次规则**（真实例：操作系统周一 1-2 节单周、周一 5-6 节与周二 1-2 节每周）。
    """

    course_name: str
    week_day: int
    start_week: int
    end_week: int
    periods: list[int]
    #: 显式的实际周集合（升序）。为空则由 ``start_week``/``end_week`` + ``week_parity`` 推导。
    weeks: list[int] = field(default_factory=list)
    #: 奇偶规则：all / odd / even（仅当 ``weeks`` 为空时生效）
    week_parity: str = PARITY_ALL
    semester: str = ""
    raw_time_slot: str = ""
    raw_week_text: str = ""
    teacher: str = ""
    classroom: str = ""
    credits: int = 0
    schedule_id: Optional[int] = None
    course_id: Optional[int] = None

    @property
    def effective_weeks(self) -> list[int]:
        """本时段**实际会上课**的周次（升序）。

        显式 ``weeks`` 优先；否则由起止周 + 奇偶规则推导。
        """
        if self.weeks:
            return list(self.weeks)
        return weeks_from_rule(self.start_week, self.end_week, self.week_parity)

    @property
    def week_count(self) -> int:
        return len(self.effective_weeks)

    def to_dict(self) -> dict:
        """序列化给前端课表页（frontend/js/timetable.js 的消费字段）。"""
        return {
            "course_id": self.course_id,
            "schedule_id": self.schedule_id,
            "course_name": self.course_name,
            "week_day": self.week_day,
            "periods": list(self.periods),
            "start_week": self.start_week,
            "end_week": self.end_week,
            "week_parity": self.week_parity,
            "effective_weeks": self.effective_weeks,
            "week_count": self.week_count,
            "time_slot": self.raw_time_slot,
            "week_text": self.raw_week_text,
            "teacher": self.teacher,
            "classroom": self.classroom,
            "credits": self.credits,
        }

    @classmethod
    def from_bridge_payload(cls, item: dict) -> Optional["CourseOccupancy"]:
        """由 Agent Bridge 返回的课程字典构建；节次不可解析时返回 None。

        周次字段的取法（兼容三种来源）：
          1. ``weeks`` 显式周集合（最准）
          2. ``week_parity`` 奇偶标记 + ``start_week``/``end_week``
          3. ``week_text`` 教务原文（如 ``"1-15单"``）—— 解析失败则退回 2
        """
        periods = parse_periods(item.get("time_slot"))
        if not periods:
            return None
        try:
            week_day = int(item.get("week_day"))
            start_week = int(item.get("start_week", 1))
            end_week = int(item.get("end_week", 16))
        except (TypeError, ValueError):
            return None
        if not 1 <= week_day <= 7 or start_week > end_week:
            return None

        # 周次规则：原文 > 显式集合 > 奇偶标记
        raw_week_text = str(item.get("week_text") or item.get("raw_week") or "").strip()
        weeks = [int(w) for w in (item.get("weeks") or []) if isinstance(w, (int, float)) or str(w).isdigit()]
        parsed_from_text = parse_week_set(raw_week_text) if raw_week_text else None
        if parsed_from_text:
            weeks = parsed_from_text
            # 原文比起止周更权威（形如 1-8,10-16 的跳周靠它才能表达）
            start_week, end_week = parsed_from_text[0], parsed_from_text[-1]

        # 奇偶：原文里若写了单/双，以原文为准；否则用显式字段。
        # （避免出现「week_text=1-15单 但 week_parity 字段还是默认 all」这种显示矛盾）
        explicit_parity = parse_week_parity(item.get("week_parity"))
        text_parity = parse_week_parity(raw_week_text) if raw_week_text else PARITY_ALL
        parity = text_parity if text_parity != PARITY_ALL else explicit_parity

        return cls(
            course_name=str(item.get("course_name") or "").strip(),
            week_day=week_day,
            start_week=start_week,
            end_week=end_week,
            periods=periods,
            weeks=sorted(set(weeks)) if weeks else [],
            week_parity=parity,
            semester=str(item.get("semester") or ""),
            raw_time_slot=str(item.get("time_slot") or ""),
            raw_week_text=raw_week_text,
            teacher=str(item.get("teacher") or ""),
            classroom=str(item.get("classroom") or ""),
            credits=int(item.get("credits") or 0),
            schedule_id=item.get("schedule_id"),
            course_id=item.get("course_id"),
        )


@dataclass
class TimeGrid:
    """周次 × 星期 × 节次 的三维占用栅格

    ``occupied[(week, day, period)]`` 存占用标签（课程名）。同一格被多门课占用
    会被如实记录在 :meth:`conflicts` 里——真实数据中确实可能出现。
    """

    weeks: int = 16
    days: int = 7
    periods_per_day: int = MAX_PERIODS_PER_DAY
    semester: str = ""
    occupied: dict[tuple[int, int, int], str] = field(default_factory=dict)
    courses: list[CourseOccupancy] = field(default_factory=list)
    unparsed: list[dict[str, Any]] = field(default_factory=list)
    skipped_other_semester: list[dict[str, Any]] = field(default_factory=list)
    clamped: list[dict[str, Any]] = field(default_factory=list)

    # ── 统计 ──

    @property
    def total_slots(self) -> int:
        return self.weeks * self.days * self.periods_per_day

    @property
    def occupied_count(self) -> int:
        return len(self.occupied)

    @property
    def occupancy_rate(self) -> float:
        return round(self.occupied_count / self.total_slots, 4) if self.total_slots else 0.0

    @property
    def anomalies(self) -> list[str]:
        """所有数据质量问题的可读摘要（供排程降级报告引用）"""
        out: list[str] = []
        if self.unparsed:
            names = "、".join(str(x.get("course_name") or "?") for x in self.unparsed[:5])
            out.append(f"{len(self.unparsed)} 门课的节次无法解析，已排除：{names}")
        if self.skipped_other_semester:
            out.append(f"{len(self.skipped_other_semester)} 门课不属于本学期，已跳过")
        if self.clamped:
            out.append(f"{len(self.clamped)} 门课的周次超出 {self.weeks} 周，已截断")
        return out

    # ── 查询 ──

    def is_free(self, week: int, day: int, period: int) -> bool:
        return (week, day, period) not in self.occupied

    def label(self, week: int, day: int, period: int) -> Optional[str]:
        return self.occupied.get((week, day, period))

    def free_periods(self, week: int, day: int) -> list[int]:
        """某周某天的空闲节次（升序）"""
        if not 1 <= week <= self.weeks or not 1 <= day <= self.days:
            return []
        return [p for p in range(1, self.periods_per_day + 1) if self.is_free(week, day, p)]

    def free_block(self, week: int, day: int, min_len: int = 1) -> Optional[list[int]]:
        """某周某天最早的一段连续空闲节次（长度 >= min_len）"""
        if min_len < 1:
            return None
        run: list[int] = []
        for p in range(1, self.periods_per_day + 1):
            if self.is_free(week, day, p):
                run.append(p)
                if len(run) >= min_len:
                    return run
            else:
                run = []
        return None

    def free_counts_by_week(self) -> dict[int, int]:
        """每周的空闲格数（升序）"""
        return {
            w: sum(
                1
                for d in range(1, self.days + 1)
                for p in range(1, self.periods_per_day + 1)
                if self.is_free(w, d, p)
            )
            for w in range(1, self.weeks + 1)
        }

    def conflicts(self) -> list[dict[str, Any]]:
        """检出同一格被多门课占用的冲突（含定位信息）。

        判定基于**各时段自己的实际周集合**，因此「单周课与双周课占同一格」
        **不算冲突** —— 两者永不在同一周相遇。旧实现按起止周整段展开，
        会把这类情况误报成冲突（真实课表实测：误报 28 处，正确值 0）。
        """
        buckets: dict[tuple[int, int, int], list[str]] = {}
        for course in self.courses:
            for week in course.effective_weeks:
                if week > self.weeks:
                    continue
                for period in course.periods:
                    key = (week, course.week_day, period)
                    buckets.setdefault(key, []).append(course.course_name)

        found: list[dict[str, Any]] = []
        for (week, day, period), names in sorted(buckets.items()):
            unique = sorted(set(names))
            if len(unique) > 1:
                found.append({
                    "week": week, "week_day": day, "period": period,
                    "courses": unique,
                    "detail": f"第{week}周 星期{day} 第{period}节 被 {len(unique)} 门课同时占用",
                })
        return found

    def parity_courses(self) -> list[CourseOccupancy]:
        """带单/双周规则的时段（供摘要与数据质量报告）"""
        return [c for c in self.courses if c.week_parity != PARITY_ALL]

    def serialize(self) -> dict[str, Any]:
        """把栅格序列化为前端可直接渲染的结构。

        存在的理由：前端切周次时**不应自己重算占用** —— 占用的正确算法
        （单双周、跳周、起止周截断、跨学期隔离）只在智能体侧实现一次，
        若前端另写一份，两边迟早漂移（本项目已踩过两次同类坑：
        演示连接器签名漂移、单双周归一化未对齐）。

        Returns:
            {
              "days": 7, "periods_per_day": 12, "weeks": 16,
              "by_week":  {"3": {"1-2": "操作系统与计算机组成原理", ...}, ...},
              "free_by_week": {"3": {"1": [3,4,7,8,11,12], ...}, ...},
            }

        键用字符串是为了 JSON 安全（JS 对象的键一律是字符串，
        若这里给 int，序列化后再解析会出现 int/str 双重身份）。
        """
        by_week: dict[str, dict[str, str]] = {}
        free_by_week: dict[str, dict[str, list[int]]] = {}
        for w in range(1, self.weeks + 1):
            cells: dict[str, str] = {}
            free: dict[str, list[int]] = {}
            for d in range(1, self.days + 1):
                free[str(d)] = self.free_periods(w, d)
                for p in range(1, self.periods_per_day + 1):
                    name = self.label(w, d, p)
                    if name:
                        cells[f"{d}-{p}"] = name
            by_week[str(w)] = cells
            free_by_week[str(w)] = free
        return {
            "days": self.days,
            "periods_per_day": self.periods_per_day,
            "weeks": self.weeks,
            "by_week": by_week,
            "free_by_week": free_by_week,
        }

    # ── 构建 ──

    @classmethod
    def from_courses(
        cls,
        courses: Iterable[dict[str, Any]],
        semester: str = "",
        weeks: int = 16,
        days: int = 7,
        periods_per_day: int = MAX_PERIODS_PER_DAY,
    ) -> "TimeGrid":
        """由桥接返回的课程列表构建栅格。

        不属于 ``semester`` 的课程会被跳过并记录（跨学期同格不是冲突）；
        节次不可解析、星期/周次非法的课程记入 ``unparsed``，不参与占用判定。
        """
        grid = cls(weeks=weeks, days=days, periods_per_day=periods_per_day,
                   semester=semester)

        for item in courses:
            if semester and str(item.get("semester") or "") != semester:
                grid.skipped_other_semester.append({
                    "course_name": item.get("course_name"),
                    "semester": item.get("semester"),
                })
                continue

            course = CourseOccupancy.from_bridge_payload(item)
            if course is None:
                grid.unparsed.append({
                    "course_name": item.get("course_name"),
                    "time_slot": item.get("time_slot"),
                    "week_day": item.get("week_day"),
                })
                continue

            # 周次按**该时段自己的规则**展开（单/双/跳周都由此正确处理），再裁剪到栅格范围
            effective = course.effective_weeks
            in_range = [w for w in effective if 1 <= w <= weeks]
            dropped = [w for w in effective if w > weeks]
            if not in_range:
                grid.clamped.append({
                    "course_name": course.course_name,
                    "reason": (
                        f"实际周次（{course.raw_week_text or effective}）全部超出栅格 {weeks} 周"
                    ),
                })
                continue
            if dropped:
                grid.clamped.append({
                    "course_name": course.course_name,
                    "reason": f"周次 {min(dropped)}-{max(dropped)} 超出栅格 {weeks} 周，已截断",
                })

            grid.courses.append(course)
            for week in in_range:
                for period in course.periods:
                    key = (week, course.week_day, period)
                    prev = grid.occupied.get(key)
                    grid.occupied[key] = (
                        f"{prev} / {course.course_name}" if prev else course.course_name
                    )

        return grid

    def summary(self) -> str:
        """一行可读摘要（进日志与降级报告）"""
        parts = [
            f"{self.semester or '未指定学期'}",
            f"{len(self.courses)} 个时段",
            f"占用 {self.occupied_count}/{self.total_slots} 格（{self.occupancy_rate:.1%}）",
        ]
        parity = self.parity_courses()
        if parity:
            parts.append(f"含单/双周 {len(parity)} 个时段")
        conflicts = self.conflicts()
        if conflicts:
            parts.append(f"冲突 {len(conflicts)} 处")
        if self.unparsed:
            parts.append(f"节次不可解析 {len(self.unparsed)} 个")
        if self.skipped_other_semester:
            parts.append(f"跨学期跳过 {len(self.skipped_other_semester)} 个")
        return " | ".join(parts)
