"""学习节奏追踪的口径测试（2026-09-21，P4-6）。

本轮在 `_generate_motivation()` 里改掉三处越界 —— 它们都属于「口径 = 契约」的违反：

  * **教师口吻**：「老师相信你可以的！」（P1 清教师侧时漏掉的一处）。
    产品收口为学生端后，系统里不该再有「老师」这个说话人。
  * **硬编码学科**：「数据结构会成为你的强项」—— 同一段文案要服务别的学科。
  * **硬编码职业**：「每一位优秀的程序员」—— 同上。

另覆盖三档分级的边界，保证改文案没有顺手改坏逻辑。
"""

from __future__ import annotations

import pytest

from src.personalization.pace_tracker import PaceTracker, StudentPace


def has_emoji(text: str) -> bool:
    allowed = {0x25CB, 0x25CF, 0x2713, 0x2715, 0x226B, 0x2016, 0x2192, 0x00B7}
    for ch in text:
        code = ord(ch)
        picto = (
            (0x1F000 <= code <= 0x1FAFF)
            or (0x2300 <= code <= 0x23FF)
            or (0x2600 <= code <= 0x27BF)
            or code in (0xFE0F, 0x200D)
        )
        if picto and code not in allowed:
            return True
    return False


ALL_URGENCIES = ("on_track", "warning", "critical", "__unknown__")


# ═══════════════════════════════════════
# 口径（本轮改的三处）
# ═══════════════════════════════════════


@pytest.mark.parametrize("urgency", ALL_URGENCIES)
def test_no_teacher_voice(urgency):
    text = PaceTracker._generate_motivation(urgency, 3, StudentPace())
    assert "老师" not in text
    assert "教师" not in text


@pytest.mark.parametrize("urgency", ALL_URGENCIES)
def test_no_hardcoded_subject_or_profession(urgency):
    """文案要能服务别的学科、别的学生 —— 不能写死学科名与职业。"""
    text = PaceTracker._generate_motivation(urgency, 3, StudentPace())
    for word in ("数据结构", "算法", "程序员", "工程师"):
        assert word not in text, f"「{word}」不该写死在这段通用文案里：{text}"


@pytest.mark.parametrize("urgency", ALL_URGENCIES)
def test_motivation_has_no_emoji(urgency):
    assert not has_emoji(PaceTracker._generate_motivation(urgency, 3, StudentPace()))


def test_warning_mentions_the_gap():
    text = PaceTracker._generate_motivation("warning", 4, StudentPace())
    assert "4" in text, text


# ═══════════════════════════════════════
# 三档分级的边界（改文案不该动逻辑）
# ═══════════════════════════════════════


def make_tracker(course_week: int = 10, points_per_week: int = 2) -> PaceTracker:
    tracker = PaceTracker()
    tracker.set_course_schedule([
        {"week": w, "topic": f"第{w}周", "points": [f"w{w}p{i}" for i in range(points_per_week)]}
        for w in range(1, course_week + 1)
    ])
    return tracker


def mastery_for(mastered: int, total: int = 20) -> dict[str, float]:
    return {f"kp{i}": 0.9 for i in range(mastered)}


@pytest.mark.parametrize(
    "mastered,expected",
    [
        # mastered=20 → int(20/20*10)=10 → gap 0 → 跟得上
        (20, "on_track"),
        # mastered=18 → int(18/20*10)=9 → gap 1 → warning
        # ⚠️ 掌握 90% 却被判「落后 1 周」—— 这正是「用掌握率折算学生周次」这个
        # **代理指标**粗糙的地方（技术亮点方案 v2 的亮点二点名要升级它）。
        # 这里把现状钉住，等 R(t) + 速度外推落地后再来改这条期望。
        (18, "warning"),
        (16, "warning"),
        (10, "critical"),
        (0, "critical"),
    ],
)
def test_urgency_levels(mastered, expected):
    tracker = make_tracker()
    report = tracker.check_pace(10, mastery_for(mastered), StudentPace())
    assert report.urgency_level == expected, (
        f"掌握 {mastered}/20 → 学生周次 {report.student_effective_week} "
        f"/ 课程周次 {report.course_week} → {report.urgency_level}"
    )


def test_on_track_has_no_gap():
    tracker = make_tracker()
    report = tracker.check_pace(10, mastery_for(20), StudentPace())
    assert report.gap_weeks <= 0
    assert report.is_on_track is True


def test_catch_up_plan_lists_missed_weeks():
    tracker = make_tracker()
    report = tracker.check_pace(10, mastery_for(6), StudentPace())
    assert report.catch_up_plan, "落后时应当给出追赶计划"
    assert len(report.catch_up_plan) <= 5


def test_catch_up_plan_falls_back_when_nothing_missed():
    tracker = make_tracker()
    report = tracker.check_pace(1, mastery_for(20), StudentPace())
    if not report.catch_up_plan:
        pytest.fail("即使没落后也应给出可执行建议，而不是空列表")
    assert isinstance(report.catch_up_plan[0], str)


def test_message_and_plan_have_no_emoji():
    tracker = make_tracker()
    report = tracker.check_pace(10, mastery_for(4), StudentPace())
    assert not has_emoji(report.message)
    assert not has_emoji(report.motivation)
    for line in report.catch_up_plan:
        assert not has_emoji(line)
