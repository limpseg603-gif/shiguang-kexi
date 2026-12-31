"""课表桥接与时间建模的单元测试（P2）。

覆盖三块：
  1. 节次解析与学期规范化（脏数据是真实存在的：自由文本节次、杂乱学期取值）
  2. 三维时间栅格（逐周展开、跨学期隔离、不可解析课程隔离、冲突定位）
  3. 桥接客户端（真地址校验、鉴权失败映射、批次语义、学期自动选择）

HTTP 层用 ``httpx.MockTransport`` 注入，不依赖课表服务是否在跑。
"""

from __future__ import annotations

import json

import httpx
import pytest

from src.connectors.timetable import (
    TimetableBridgeError,
    TimetableClient,
    _normalize_base_url,
)
from src.scheduling.slots import (
    MAX_PERIODS_PER_DAY,
    TimeGrid,
    current_semester,
    normalize_semester,
    parse_periods,
    parse_time_slot,
    rank_semesters,
)


# ═══════════════════════════════════════
# 1. 节次解析
# ═══════════════════════════════════════

@pytest.mark.parametrize("raw,expected", [
    ("1-2节", [1, 2]),
    ("3节", [3]),
    ("第5节", [5]),
    ("1-2,5-6节", [1, 2, 5, 6]),
    ("1-2、5-6", [1, 2, 5, 6]),
    ("  1-2 节  ", [1, 2]),
    ("5-6,1-2节", [1, 2, 5, 6]),      # 乱序输入也给出稳定结果
    ("1-2节", [1, 2]),
])
def test_parse_periods_valid(raw, expected):
    assert parse_periods(raw) == expected


@pytest.mark.parametrize("raw", [
    "上午", "", "   ", None, "13节", "0节", "5-3节", "1-2节节", "第一节", "1..2",
])
def test_parse_periods_invalid(raw):
    """无法解析一律返回 None —— 调用方据此隔离脏数据，而不是让排程崩掉"""
    assert parse_periods(raw) is None


def test_parse_periods_boundary():
    top = f"{MAX_PERIODS_PER_DAY}节"
    assert parse_periods(top) == [MAX_PERIODS_PER_DAY]
    assert parse_periods(f"{MAX_PERIODS_PER_DAY + 1}节") is None


def test_parse_time_slot_folds_range():
    """不连续写法折叠为跨度区间（仅供展示；占用判定须用 parse_periods）"""
    slot = parse_time_slot("1-2,5-6节")
    assert (slot.start_period, slot.end_period) == (1, 6)
    assert slot.length == 6
    assert parse_time_slot("上午") is None


# ═══════════════════════════════════════
# 2. 学期规范化
# ═══════════════════════════════════════

@pytest.mark.parametrize("raw,expected", [
    ("2025-2026-2", "2025-2026-2"),
    ("2026-2027-3", "2026-2027-3"),   # 夏季学期编号合法
    (" 2025-2026-2 ", "2025-2026-2"),
    ("2025－2026－1", "2025-2026-1"),  # 全角连字符
])
def test_normalize_semester_valid(raw, expected):
    assert normalize_semester(raw) == expected


@pytest.mark.parametrize("raw", ["2025-2027-1", "2025-2026-9", "2025-2026", "abc", "", None])
def test_normalize_semester_invalid(raw):
    assert normalize_semester(raw) is None


def test_rank_semesters_counts_first():
    """排序必须课程数优先：真实数据里"最新"学期可能只有 1 门课"""
    courses = [
        {"semester": "2025-2026-2"}, {"semester": "2025-2026-2"}, {"semester": "2025-2026-2"},
        {"semester": "2026-2027-3"},
        {"semester": "乱写"},
    ]
    ranked = rank_semesters(courses)
    assert ranked[0]["semester"] == "2025-2026-2"
    assert ranked[0]["course_count"] == 3
    assert all(r["valid"] for r in ranked[:2])
    assert ranked[-1]["semester"] == "乱写"      # 非法值沉底
    assert ranked[-1]["valid"] is False


# ═══════════════════════════════════════
# 3. 三维时间栅格
# ═══════════════════════════════════════

def _course(name="数据结构", week_day=1, slot="1-2节", start=1, end=16,
            semester="2025-2026-2"):
    return {
        "course_name": name, "week_day": week_day, "time_slot": slot,
        "start_week": start, "end_week": end, "semester": semester,
        "teacher": "t", "classroom": "c", "credits": 2,
    }


def test_grid_expands_across_weeks():
    """一门课在起止周的每个星期上都占用 —— 逐周展开是正确性的前提"""
    grid = TimeGrid.from_courses([_course(start=3, end=5)], semester="2025-2026-2")
    assert grid.occupied_count == 3 * 2          # 3 周 × 2 节
    for week in (3, 4, 5):
        assert not grid.is_free(week, 1, 1)
        assert not grid.is_free(week, 1, 2)
    for week in (1, 2, 6, 16):
        assert grid.is_free(week, 1, 1)
        assert grid.is_free(week, 1, 2)


def test_grid_isolates_other_semesters():
    """跨学期同格不是冲突，必须被排除"""
    courses = [
        _course("本学期课", week_day=1, semester="2025-2026-2"),
        _course("未来学期课", week_day=1, semester="2026-2027-3"),
    ]
    grid = TimeGrid.from_courses(courses, semester="2025-2026-2")
    assert [c.course_name for c in grid.courses] == ["本学期课"]
    assert len(grid.skipped_other_semester) == 1
    assert grid.conflicts() == []


def test_grid_isolates_unparseable_courses():
    """节次无法解析的课被隔离并如实上报，不参与占用判定"""
    grid = TimeGrid.from_courses(
        [_course("正常课"), _course("坏课", slot="上午")], semester="2025-2026-2"
    )
    assert [c.course_name for c in grid.courses] == ["正常课"]
    assert len(grid.unparsed) == 1
    assert any("无法解析" in a for a in grid.anomalies)


def test_grid_clamps_weeks_beyond_range():
    grid = TimeGrid.from_courses([_course(start=10, end=20)], semester="2025-2026-2", weeks=16)
    assert grid.occupied_count == 7 * 2          # 第 10..16 周
    assert grid.clamped and "截断" in grid.clamped[0]["reason"]


def test_grid_records_week_beyond_range():
    grid = TimeGrid.from_courses([_course(start=20, end=22)], semester="2025-2026-2", weeks=16)
    assert grid.courses == []
    assert grid.clamped and "超出" in grid.clamped[0]["reason"]


def test_grid_occupancy_rate_and_free():
    grid = TimeGrid.from_courses([_course()], semester="2025-2026-2")
    assert grid.total_slots == 16 * 7 * MAX_PERIODS_PER_DAY
    assert grid.occupancy_rate == round(32 / grid.total_slots, 4)
    assert grid.free_periods(1, 1) == list(range(3, MAX_PERIODS_PER_DAY + 1))
    assert grid.free_block(1, 1, min_len=2) == [3, 4]
    assert grid.free_block(1, 7, min_len=1) == [1]
    assert grid.free_periods(1, 8) == []         # 星期越界


def test_grid_detects_same_slot_conflict():
    """真实数据里同一学生同学期无冲突，故此处构造用例验证诊断能力"""
    grid = TimeGrid.from_courses(
        [_course("A课"), _course("B课")], semester="2025-2026-2"
    )
    conflicts = grid.conflicts()
    assert len(conflicts) == 32                   # 16 周 × 2 节
    first = conflicts[0]
    assert first["week"] == 1 and first["week_day"] == 1 and first["period"] == 1
    assert first["courses"] == ["A课", "B课"]
    assert "第1周 星期1 第1节" in first["detail"]


def test_grid_summary_readable():
    grid = TimeGrid.from_courses([_course(), _course("坏课", slot="上午")],
                                 semester="2025-2026-2")
    summary = grid.summary()
    # 粒度用「个时段」而非「门课」：同一门课可有多个时段，各自周次规则不同（2026-09-18）
    assert "2025-2026-2" in summary and "1 个时段" in summary and "节次不可解析 1 个" in summary


# ═══════════════════════════════════════
# 4. 桥接客户端
# ═══════════════════════════════════════

def test_base_url_rejected_at_construction():
    """坏地址必须在构造期就报错 —— httpx.InvalidURL 不是 HTTPError 的子类"""
    for bad in ("127.0.0.1:8080", "http://127.0.0.1:9x", "", "ftp://x"):
        with pytest.raises(TimetableBridgeError):
            TimetableClient(base_url=bad)


def test_base_url_normalized():
    assert _normalize_base_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"


async def test_missing_token_fails_fast():
    client = TimetableClient(base_url="http://127.0.0.1:8080", token="")
    with pytest.raises(TimetableBridgeError) as ei:
        await client.ping()
    assert ei.value.code == "bridge_disabled"


def _client(handler, token="tok") -> TimetableClient:
    return TimetableClient(base_url="http://timetable.local", token=token,
                           transport=httpx.MockTransport(handler))


async def test_sends_token_header_and_parses_courses():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["token"] = request.headers.get("X-Agent-Token")
        return httpx.Response(200, json={"ok": True, "count": 1, "courses": [_course()]})

    courses = await _client(handler).list_courses("sdyh", semester="2025-2026-2")
    assert seen["path"] == "/agent-bridge/courses/"
    assert seen["token"] == "tok"
    assert len(courses) == 1 and courses[0]["course_name"] == "数据结构"


async def test_401_is_mapped_to_friendly_reason():
    def handler(request):
        return httpx.Response(401, json={"error": "unauthorized", "detail": "缺少或错误的 X-Agent-Token"})

    with pytest.raises(TimetableBridgeError) as ei:
        await _client(handler).ping()
    assert ei.value.code == "unauthorized" and ei.value.status == 401
    assert "Token" in ei.value.friendly


async def test_503_bridge_disabled():
    def handler(request):
        return httpx.Response(503, json={"error": "bridge_disabled", "detail": "未配置"})

    with pytest.raises(TimetableBridgeError) as ei:
        await _client(handler).ping()
    assert ei.value.code == "bridge_disabled"
    assert "凭据" in ei.value.friendly


async def test_unreachable_service():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(TimetableBridgeError) as ei:
        await _client(handler).ping()
    assert ei.value.code == "unreachable"


async def test_non_json_response():
    def handler(request):
        return httpx.Response(200, text="<html>login</html>")

    with pytest.raises(TimetableBridgeError) as ei:
        await _client(handler).list_courses("sdyh")
    assert ei.value.code == "bad_response"


async def test_import_rejects_bad_semester_before_http():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    with pytest.raises(TimetableBridgeError) as ei:
        await _client(handler).import_courses("sdyh", "2025-2027-1", [_course()])
    assert ei.value.code == "bad_semester"
    assert calls == [], "学期非法时不应发出任何请求"


async def test_import_sends_normalized_semester_and_body():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={
            "ok": True, "received": 1, "created_courses": 1,
            "created_schedules": 1, "already_present": 0, "errors": [],
        })

    result = await _client(handler).import_courses("sdyh", " 2025-2026-2 ", [_course()])
    assert captured["body"]["semester"] == "2025-2026-2"
    assert captured["body"]["username"] == "sdyh"
    assert result["created_schedules"] == 1


async def test_batch_partial_errors_are_visible():
    """批次语义：HTTP 200 但 ok=false —— 调用方必须读 ok/errors"""
    def handler(request):
        return httpx.Response(200, json={
            "ok": False, "received": 2, "created_courses": 1, "created_schedules": 1,
            "already_present": 0,
            "errors": [{"index": 1, "reason": "time_slot 格式非法：'上午'"}],
        })

    result = await _client(handler).import_courses("sdyh", "2025-2026-2", [_course()])
    assert result["ok"] is False and len(result["errors"]) == 1


async def test_fetch_grid_picks_richest_semester():
    """自动选学期必须选中课程最多的那个，且只纳入该学期"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "count": 3, "courses": [
            _course("本学期A", week_day=1, semester="2025-2026-2"),
            _course("本学期B", week_day=2, semester="2025-2026-2"),
            _course("未来学期", week_day=1, semester="2026-2027-3"),
        ]})

    courses, grid = await _client(handler).fetch_grid("sdyh")
    assert grid.semester == "2025-2026-2"
    assert sorted(c.course_name for c in grid.courses) == ["本学期A", "本学期B"]
    assert len(courses) == 3


async def test_fetch_grid_no_valid_semester():
    def handler(request):
        return httpx.Response(200, json={"ok": True, "count": 1,
                                         "courses": [_course(semester="乱写")]})

    with pytest.raises(TimetableBridgeError) as ei:
        await _client(handler).fetch_grid("sdyh")
    assert ei.value.code == "no_valid_semester"


async def test_fetch_grid_respects_explicit_semester():
    def handler(request):
        return httpx.Response(200, json={"ok": True, "count": 3, "courses": [
            _course("A", week_day=1, semester="2025-2026-2"),
            _course("B", week_day=2, semester="2025-2026-2"),
            _course("C", week_day=1, semester="2026-2027-3"),
        ]})

    _, grid = await _client(handler).fetch_grid("sdyh", semester="2026-2027-3")
    assert grid.semester == "2026-2027-3"
    assert [c.course_name for c in grid.courses] == ["C"]


# ═══════════════════════════════════════
# 当前学期推算（对齐基准）
# ═══════════════════════════════════════

@pytest.mark.parametrize("today,expected", [
    # 秋季：8-12 月
    ("2026-09-18", "2026-2027-1"),
    ("2026-08-01", "2026-2027-1"),
    ("2026-12-31", "2026-2027-1"),
    # 寒假前后：1-2 月仍属上一学年第二学期
    ("2027-01-05", "2026-2027-2"),
    ("2027-02-28", "2026-2027-2"),
    # 春季：3-7 月
    ("2027-03-01", "2026-2027-2"),
    ("2027-06-30", "2026-2027-2"),
])
def test_current_semester(today, expected):
    from datetime import date
    y, m, d = (int(x) for x in today.split("-"))
    got = current_semester(date(y, m, d))
    assert got == expected
    assert normalize_semester(got) == got, "推算结果必须是合法学期格式"


def test_current_semester_differs_from_rank_semesters_policy():
    """两者的取舍不同，不能互相替代：

    current_semester = "现在是什么学期"（对齐基准）；
    rank_semesters   = "排课表该排哪个学期"（课程数优先，避免排出空课表）。
    """
    from datetime import date
    courses = [
        {"semester": "2025-2026-2"},
        {"semester": "2025-2026-2"},
        {"semester": "2026-2027-1"},
    ]
    now = current_semester(date(2026, 9, 18))
    best = rank_semesters(courses)[0]["semester"]
    assert now == "2026-2027-1"
    assert best == "2025-2026-2"
    assert now != best


# ═══════════════════════════════════════
# 用户名解析（缺失时给可读报错，而不是把空串发给桥接）
# ═══════════════════════════════════════

def test_resolve_username_uses_argument():
    assert TimetableClient._resolve_username("alice") == "alice"
    assert TimetableClient._resolve_username("  bob  ") == "bob"


def test_resolve_username_falls_back_to_settings(monkeypatch):
    from src.connectors import timetable as mod
    monkeypatch.setattr(mod.settings, "timetable_username", "sdyh", raising=False)
    assert TimetableClient._resolve_username(None) == "sdyh"
    assert TimetableClient._resolve_username("") == "sdyh"


def test_resolve_username_raises_when_unconfigured(monkeypatch):
    from src.connectors import timetable as mod
    monkeypatch.setattr(mod.settings, "timetable_username", "", raising=False)
    with pytest.raises(TimetableBridgeError) as exc:
        TimetableClient._resolve_username(None)
    assert exc.value.code == "username_missing"
    # 面向学生的提示不能是空的
    assert exc.value.friendly


# ═══════════════════════════════════════
# 周次规则：周集合表示（2026-09-18 层1）
# ═══════════════════════════════════════

from src.scheduling.slots import (  # noqa: E402
    PARITY_ALL,
    PARITY_EVEN,
    PARITY_ODD,
    CourseOccupancy,
    parse_week_set,
    weeks_from_rule,
)


@pytest.mark.parametrize("raw,expected", [
    ("单", PARITY_ODD), ("单周", PARITY_ODD), ("1-15单", PARITY_ODD), ("odd", PARITY_ODD),
    ("双", PARITY_EVEN), ("双周", PARITY_EVEN), ("2-16双", PARITY_EVEN), ("even", PARITY_EVEN),
    ("", PARITY_ALL), (None, PARITY_ALL), ("每周", PARITY_ALL),
])
def test_parse_week_parity(raw, expected):
    from src.scheduling.slots import parse_week_parity
    assert parse_week_parity(raw) == expected


@pytest.mark.parametrize("start,end,parity,expected", [
    (1, 16, PARITY_ALL, list(range(1, 17))),
    (1, 15, PARITY_ODD, [1, 3, 5, 7, 9, 11, 13, 15]),
    (2, 16, PARITY_EVEN, [2, 4, 6, 8, 10, 12, 14, 16]),
    (1, 12, PARITY_EVEN, [2, 4, 6, 8, 10, 12]),
    (5, 3, PARITY_ALL, []),          # 区间倒置
    (0, 5, PARITY_ALL, []),          # 起始周非法
])
def test_weeks_from_rule(start, end, parity, expected):
    assert weeks_from_rule(start, end, parity) == expected


@pytest.mark.parametrize("raw,expected_len", [
    ("1-16", 16),
    ("1-15单", 8),
    ("2-16双", 8),
    ("1-8,10-16", 15),      # 跳周
    ("1-8、10-16", 15),      # 中文顿号
    ("第3-5周", 3),
    ("3节", None),           # 不是周次
    ("上午", None),
    ("", None),
    (None, None),
])
def test_parse_week_set(raw, expected_len):
    got = parse_week_set(raw)
    if expected_len is None:
        assert got is None
    else:
        assert got is not None and len(got) == expected_len
        assert got == sorted(set(got)), "周集合须去重且升序"


def test_parse_week_set_jump_weeks_exact():
    """跳周必须精确表达 —— 这是选「周集合」而非「单/双/全三态」的理由。"""
    assert parse_week_set("1-8,10-16") == [1,2,3,4,5,6,7,8,10,11,12,13,14,15,16]
    assert 9 not in parse_week_set("1-8,10-16")


def test_course_effective_weeks_prefers_explicit_set():
    c = CourseOccupancy(course_name="X", week_day=1, start_week=1, end_week=16,
                        periods=[1, 2], weeks=[2, 4, 6])
    assert c.effective_weeks == [2, 4, 6]
    assert c.week_count == 3


def test_course_effective_weeks_derives_from_parity():
    c = CourseOccupancy(course_name="X", week_day=1, start_week=1, end_week=15,
                        periods=[1, 2], week_parity=PARITY_ODD)
    assert c.week_count == 8
    assert c.effective_weeks[0] == 1 and c.effective_weeks[-1] == 15


def test_same_course_multi_slot_different_parity():
    """核心真实场景：同一门课多个时段，各时段周次规则不同。

    真实样本「操作系统与计算机组成原理」：周一1-2 单周、周一5-6 与周二1-2 每周。
    """
    grid = TimeGrid.from_courses([
        {"course_name": "操作系统与计算机组成原理", "week_day": 1, "time_slot": "1-2节",
         "start_week": 1, "end_week": 15, "week_parity": "单", "semester": "S"},
        {"course_name": "操作系统与计算机组成原理", "week_day": 1, "time_slot": "5-6节",
         "start_week": 1, "end_week": 16, "semester": "S"},
        {"course_name": "操作系统与计算机组成原理", "week_day": 2, "time_slot": "1-2节",
         "start_week": 1, "end_week": 16, "semester": "S"},
    ], semester="S")
    assert len(grid.courses) == 3, "三个时段应各自成为一条占用记录"
    assert len(grid.parity_courses()) == 1
    # 单周时段：双周的周一 1-2 节是空的
    assert grid.label(1, 1, 1) == "操作系统与计算机组成原理"      # 第1周（单）有课
    assert grid.is_free(2, 1, 1), "第2周（双）周一1-2节应空闲"
    # 每周时段：单双周都有
    assert grid.label(1, 1, 5) and grid.label(2, 1, 5)


def test_single_and_double_week_same_slot_is_not_conflict():
    """回归锁：单周课与双周课占同一格**不是冲突**（永不在同一周相遇）。

    旧实现按起止周整段展开，真实课表实测误报 28 处，正确值为 0。
    """
    grid = TimeGrid.from_courses([
        {"course_name": "A课", "week_day": 3, "time_slot": "1-2节",
         "start_week": 1, "end_week": 15, "week_parity": "单", "semester": "S"},
        {"course_name": "B课", "week_day": 3, "time_slot": "1-2节",
         "start_week": 2, "end_week": 16, "week_parity": "双", "semester": "S"},
    ], semester="S")
    assert grid.conflicts() == [], f"不应有冲突，实际：{grid.conflicts()}"
    # 单周只有 A、双周只有 B
    assert grid.label(1, 3, 1) == "A课"
    assert grid.label(2, 3, 1) == "B课"


def test_real_conflict_still_detected_with_parity():
    """加了周次规则也不能漏报真冲突：同为每周的两门课占同格仍是冲突。"""
    grid = TimeGrid.from_courses([
        {"course_name": "A课", "week_day": 3, "time_slot": "1-2节",
         "start_week": 1, "end_week": 16, "semester": "S"},
        {"course_name": "B课", "week_day": 3, "time_slot": "1-2节",
         "start_week": 1, "end_week": 16, "semester": "S"},
    ], semester="S")
    assert len(grid.conflicts()) == 32      # 16 周 × 2 节
    # 同为单周也仍然冲突
    grid2 = TimeGrid.from_courses([
        {"course_name": "A课", "week_day": 3, "time_slot": "1-2节",
         "start_week": 1, "end_week": 15, "week_parity": "单", "semester": "S"},
        {"course_name": "B课", "week_day": 3, "time_slot": "1-2节",
         "start_week": 1, "end_week": 15, "week_parity": "单", "semester": "S"},
    ], semester="S")
    assert len(grid2.conflicts()) == 16     # 8 周 × 2 节


def test_parity_reduces_occupancy():
    """占用格数必须因周次规则而减少（否则周次规则没生效）。"""
    every = TimeGrid.from_courses([
        {"course_name": "A", "week_day": 1, "time_slot": "1-2节",
         "start_week": 1, "end_week": 16, "semester": "S"}], semester="S")
    odd = TimeGrid.from_courses([
        {"course_name": "A", "week_day": 1, "time_slot": "1-2节",
         "start_week": 1, "end_week": 15, "week_parity": "单", "semester": "S"}], semester="S")
    assert every.occupied_count == 32
    assert odd.occupied_count == 16


def test_free_periods_differ_by_week_under_parity():
    """空闲格必须按周分化 —— 这是排程（亮点三）正确的前提。"""
    grid = TimeGrid.from_courses([
        {"course_name": "单周课", "week_day": 1, "time_slot": "1-2节",
         "start_week": 1, "end_week": 15, "week_parity": "单", "semester": "S"}], semester="S")
    assert grid.free_periods(1, 1) != grid.free_periods(2, 1), "单周与双周的空闲格应不同"
    assert 1 not in grid.free_periods(1, 1) and 1 in grid.free_periods(2, 1)


def test_weeks_truncated_by_grid_range():
    grid = TimeGrid.from_courses([
        {"course_name": "A", "week_day": 1, "time_slot": "1-2节",
         "start_week": 1, "end_week": 20, "week_parity": "单", "semester": "S"}],
        semester="S", weeks=16)
    assert grid.occupied_count == 16          # 1,3,…,15 共 8 周 × 2 节
    assert any("超出栅格" in c["reason"] for c in grid.clamped)


# ═══════════════════════════════════════
# 导入时的周次归一化（跨项目契约）
# ═══════════════════════════════════════

async def test_import_normalizes_week_parity_before_sending():
    """导入前必须把教务原文的「单/双」归一化为 odd/even。

    桥接只接受 ``all``/``odd``/``even`` 三态枚举（严格校验是刻意的）。
    2026-09-18 实测：未归一化时 15 条里有 3 条被整条拒绝
    （``week_parity 非法：'单'（应为 all/odd/even）``），
    而那 3 条正是单/双周课 —— 恰恰是最不能丢的。
    """
    captured: dict = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "ok": True, "received": 3, "created_courses": 3,
            "created_schedules": 3, "already_present": 0, "errors": [],
        })

    await _client(handler).import_courses("sdyh", "2025-2026-2", [
        {"course_name": "A", "time_slot": "1-2节", "week_day": 1, "week_parity": "单"},
        {"course_name": "B", "time_slot": "3-4节", "week_day": 2, "week_parity": "双周"},
        {"course_name": "C", "time_slot": "5-6节", "week_day": 3, "week_parity": "每"},
    ])
    assert [c["week_parity"] for c in captured["body"]["courses"]] == ["odd", "even", "all"]


async def test_import_keeps_week_text_verbatim():
    """week_text 是教务原文，原样透传（解析归智能体侧，原样保留便于追溯）。"""
    captured: dict = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "received": 1, "created_courses": 1,
                                         "created_schedules": 1, "already_present": 0, "errors": []})

    await _client(handler).import_courses("sdyh", "2025-2026-2", [
        {"course_name": "A", "time_slot": "1-2节", "week_day": 1, "week_text": "1-8,10-16"},
    ])
    assert captured["body"]["courses"][0]["week_text"] == "1-8,10-16"
