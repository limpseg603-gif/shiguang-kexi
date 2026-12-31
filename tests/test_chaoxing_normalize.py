"""
T6a 单测 — 超星连接器解析纯函数（离线，零浏览器零网络）

测试输入源自探针存证的真实 DOM 结构：
- 作业条目字段形态：data/evidence/t6a_r4_work_item.json（li.lookLi）
- 章节进度文本形态：data/evidence/t6a_r5_chapter.json（已完成任务点: 0/0）
- mock 策略：T6a 起真实抓取失败显式抛 ConnectorError，静默 mock 已禁止
"""

from __future__ import annotations

from src.connectors.chaoxing import (
    ChaoxingConnector,
    ConnectorError,
    KNOWN_COURSES,
    _clean_teacher,
    clean_text,
    normalize_assignment,
    normalize_chapter,
    normalize_course_stats,
    normalize_student,
    normalize_topic,
    parse_progress,
)


# ═══════════════════════════════════════
# clean_text / parse_progress
# ═══════════════════════════════════════

def test_clean_text_collapses_whitespace():
    assert clean_text("  算法设计 \n") == "算法设计"
    assert clean_text("第 12 周  回溯\n算法") == "第 12 周 回溯 算法"
    assert clean_text("") == ""
    assert clean_text(None) == ""


def test_parse_progress_from_evidence_format():
    # t6a_r5 章节 iframe 真实文本形态
    assert parse_progress("已完成任务点: 0/0") == (0, 0)
    assert parse_progress("已完成任务点: 3/12") == (3, 12)
    assert parse_progress("14/15") == (14, 15)  # t6a_r3 作业进度形态
    assert parse_progress("无进度信息") == (0, 0)
    assert parse_progress("") == (0, 0)


# ═══════════════════════════════════════
# normalize_chapter
# ═══════════════════════════════════════

def test_normalize_chapter_with_progress_and_sections():
    raw = {
        "name": " 第一章 算法基础 \n",
        "progress_text": "已完成任务点: 3/12",
        "sections": [" 1.1 算法概念 ", "", "1.2 复杂度分析\n"],
    }
    ch = normalize_chapter(raw)
    assert ch == {
        "name": "第一章 算法基础",
        "task_done": 3,
        "task_total": 12,
        "sections": ["1.1 算法概念", "1.2 复杂度分析"],
    }


def test_normalize_chapter_empty_progress_defaults_zero():
    ch = normalize_chapter({"name": "第二章", "progress_text": "", "sections": []})
    assert ch["task_done"] == 0 and ch["task_total"] == 0


# ═══════════════════════════════════════
# normalize_assignment（存证 t6a_r4_work_item.json 真实字段）
# ═══════════════════════════════════════

def test_normalize_assignment_from_evidence_fields():
    """作业条目字段与 t6a_r4 存证一致：算法设计/100分/已完成"""
    raw = {
        "title": "算法设计     ",
        "url": "https://mooc1-1.chaoxing.com/mooc-ans/work/selectWorkQuestionYiPiYue?workId=53897716",
        "start_time": "2026-06-02 15:30",
        "deadline": "2026-06-23 15:30",
        "status": "已完成",
        "score_text": "100分",
    }
    a = normalize_assignment(raw)
    assert a["title"] == "算法设计"
    assert a["status"] == "已完成"
    assert a["score"] == 100.0
    assert a["score_text"] == "100分"
    assert a["deadline"] == "2026-06-23 15:30"


def test_normalize_assignment_without_score():
    a = normalize_assignment({"title": "第8周 课堂作业", "score_text": ""})
    assert a["score"] is None
    assert a["score_text"] == ""


# ═══════════════════════════════════════
# normalize_topic
# ═══════════════════════════════════════

def test_normalize_topic_fields():
    t = normalize_topic({
        "title": " 动态规划状态转移疑问 \n",
        "author": " 林一 ",
        "time": "2026-06-20",
        "reply_count": 5,
        "url": "https://example/topic/1",
    })
    assert t["title"] == "动态规划状态转移疑问"
    assert t["author"] == "林一"
    assert t["reply_count"] == 5


# ═══════════════════════════════════════
# T6b: normalize_student（tcm/course-manage 全部学生）
# ═══════════════════════════════════════

def test_normalize_student_header_driven():
    """表头驱动：姓名|学号/工号|院系|专业|班级|加入时间|操作"""
    headers = ["姓名", "学号/工号", "院系", "专业", "班级", "加入时间", "操作"]
    cells = ["龙继勇", "405364498", "信息工程学院", "人工智能", "24人工智能2班", "03-03", "移除"]
    s = normalize_student({"cells": cells, "headers": headers})
    assert s == {
        "name": "龙继勇",
        "student_id": "405364498",
        "dept": "信息工程学院",
        "major": "人工智能",
        "class_name": "24人工智能2班",
        "joined": "03-03",
    }


def test_normalize_student_fallback_no_headers():
    """无表头回退：识别真实 DOM 列序 [学号, 姓名, 工号, 院系, 专业, 班级, 加入时间]"""
    # T6b 实测「全部学生」行形态：学号|姓名|工号|院系|专业|班级|加入时间|移除
    cells = ["405364498", "龙继勇", "244820637", "信息工程学院",
             "人工智能", "24人工智能2班", "03-03", "移除"]
    s = normalize_student({"cells": cells})
    assert s["name"] == "龙继勇"
    assert s["student_id"] == "405364498"
    assert s["dept"] == "信息工程学院"
    assert s["class_name"] == "24人工智能2班"


def test_normalize_student_invalid_row_empty():
    """无效行（不足2列/无学号）→ {}（过滤用）"""
    assert normalize_student({"cells": ["移除"]}) == {}
    assert normalize_student({"cells": ["张三", "李四"]}) == {}  # 无学号特征


# ═══════════════════════════════════════
# T6b: normalize_course_stats（stat2-vue/stat）
# ═══════════════════════════════════════

def test_normalize_course_stats_metrics():
    """统计文本行 → {key, value}（数值去逗号）"""
    assert normalize_course_stats({"text": "选课学生数127人"})["value"] == 127
    assert normalize_course_stats({"text": "班级数4个"})["value"] == 4
    assert normalize_course_stats({"text": "课程活动数9,268次"})["value"] == 9268
    assert normalize_course_stats({"text": "课程访问量(pv值)40,993次"})["value"] == 40993
    assert normalize_course_stats({"text": "无指标"}) == {}


# ═══════════════════════════════════════
# 课程注册表与错误策略
# ═══════════════════════════════════════

def test_known_courses_registry():
    """目标课程在注册表内（T0 存证：算法设计与分析 / 数据结构与算法）"""
    assert KNOWN_COURSES["250809520"]["clazz_id"] == "139963209"
    assert KNOWN_COURSES["219699959"]["name"] == "数据结构与算法"


def test_resolve_course_auto_clazz_id():
    c = ChaoxingConnector()
    course_id, clazz_id, cpi = c._resolve_course("250809520")
    assert clazz_id == "139963209"
    assert cpi  # DEFAULT_CPI 非空


def test_resolve_course_unknown_raises():
    """未知课程缺 clazz_id → 显式 ConnectorError（禁止静默降级）"""
    c = ChaoxingConnector()
    try:
        c._resolve_course("999999999")
    except ConnectorError as e:
        assert "clazz_id" in str(e)
    else:
        raise AssertionError("未知课程应抛 ConnectorError")


def test_mock_chapters_kept_for_tests_only():
    """mock 数据保留可用但结构与真实输出一致（name/task_done/task_total/sections）"""
    mocks = ChaoxingConnector._mock_chapters()
    assert mocks and all(
        set(m.keys()) == {"name", "task_done", "task_total", "sections"}
        for m in mocks
    )