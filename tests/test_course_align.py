"""课程对齐算法的单元测试。

覆盖四类事实：
  1. 学期后缀解析（三种实测写法）与「课程名内的年份不被误剥」
  2. 相似度打分（完全一致 / 子串 / difflib）
  3. 三段分类的正确性（已确认 / 模糊 / 不在课表）
  4. 二次确认与歧义处理（同名多条不猜、学期锁定、教师锁定）

另有一条**不变式**断言：任何一条学习通课程都必须落在三段之一里，
不允许出现"被静默过滤掉"的黑洞（与项目「禁止静默降级」的约定一致）。
"""

from __future__ import annotations

import pytest

from src.scheduling.align import (
    BUCKET_CONFIRMED,
    BUCKET_FUZZY,
    BUCKET_UNRELATED,
    FUZZY_FLOOR,
    align,
    extract_semester_hint,
    name_similarity,
    normalize_course_name,
    strip_semester_suffix,
)


# ═══════════════════════════════════════
# 1. 学期后缀解析
# ═══════════════════════════════════════

@pytest.mark.parametrize("raw,expected", [
    # 实测到的三种真实写法
    ("高等数学A1 25-26（1）", "2025-2026-1"),
    ("高等数学A2 24-25（2）", "2024-2025-2"),
    ("数据分析程序设计【2024-2025-2】", "2024-2025-2"),
    ("马克思主义基本原理（2025-2026学年第二学期）", "2025-2026-2"),
    ("某课程（2025-2026学年第一学期）", "2025-2026-1"),
    ("某课程(2025-2026-3)", "2025-2026-3"),
    # 无后缀
    ("算法设计与分析", None),
    ("编程实训", None),
    ("", None),
    (None, None),
])
def test_extract_semester_hint(raw, expected):
    assert extract_semester_hint(raw) == expected


def test_strip_semester_suffix_keeps_rest():
    assert strip_semester_suffix("高等数学A1 25-26（1）").strip() == "高等数学A1"
    assert strip_semester_suffix("数据分析程序设计【2024-2025-2】").strip() == "数据分析程序设计"
    assert (
        strip_semester_suffix("马克思主义基本原理（2025-2026学年第二学期）").strip()
        == "马克思主义基本原理"
    )
    # 无后缀的原样返回
    assert strip_semester_suffix("算法设计与分析") == "算法设计与分析"


# ═══════════════════════════════════════
# 2. 归一化
# ═══════════════════════════════════════

def test_normalize_strips_suffix():
    assert normalize_course_name("高等数学A1 25-26（1）") == normalize_course_name("高等数学A1")
    assert normalize_course_name("数据分析程序设计【2024-2025-2】") == "数据分析程序设计"


def test_normalize_keeps_year_inside_course_name():
    """课程名里的年份是名称的一部分，不能被当成学期后缀剥掉。"""
    name = "2025习近平新时代中国特色社会主义思想概论"
    assert normalize_course_name(name) == name
    assert extract_semester_hint(name) is None


def test_normalize_ignores_whitespace_and_fullwidth():
    assert normalize_course_name(" 数据结构 与 算法 ") == normalize_course_name("数据结构与算法")
    assert normalize_course_name("Ａ１课程") == normalize_course_name("A1课程")


def test_normalize_empty():
    assert normalize_course_name("") == ""
    assert normalize_course_name(None) == ""


# ═══════════════════════════════════════
# 3. 相似度
# ═══════════════════════════════════════

def test_similarity_levels():
    assert name_similarity("数据结构", "数据结构") == 1.0
    assert name_similarity("高等数学", "高等数学a1") == 0.85
    assert name_similarity("高等数学a1", "高等数学") == 0.85
    # 部分重合落在中间区间
    mid = name_similarity("算法设计与分析", "数据分析程序设计")
    assert 0.0 < mid < 0.85
    # 完全无关
    assert name_similarity("", "数据结构") == 0.0


# ═══════════════════════════════════════
# 4. 三段分类
# ═══════════════════════════════════════

def test_exact_single_match_is_confirmed():
    r = align(
        [{"name": "算法设计与分析", "teacher": "吕新荣", "id": "1", "clazz_id": "11"}],
        [{"course_name": "算法设计与分析", "teacher": "吕新荣", "semester": "2026-2027-1"}],
    )
    assert len(r.confirmed) == 1
    c = r.confirmed[0]
    assert c.bucket == BUCKET_CONFIRMED
    assert c.score == 1.0
    assert "名称完全一致" in c.reason
    assert len(r.fuzzy) == 0 and len(r.unrelated) == 0


def test_substring_match_is_fuzzy_not_confirmed():
    """子串关系只算模糊 —— 「已确认」段的语义是 100% 正确。"""
    r = align(
        [{"name": "高等数学"}],
        [{"course_name": "高等数学A1", "semester": "2025-2026-1"}],
    )
    assert len(r.confirmed) == 0
    assert len(r.fuzzy) == 1
    assert r.fuzzy[0].bucket == BUCKET_FUZZY
    assert "包含" in r.fuzzy[0].reason


def test_unrelated_course():
    r = align(
        [{"name": "恋爱观"}, {"name": "算法设计与分析"}],
        [{"course_name": "算法设计与分析", "semester": "2026-2027-1"}],
    )
    assert len(r.confirmed) == 1
    assert len(r.unrelated) == 1
    assert r.unrelated[0].chaoxing_name == "恋爱观"
    assert r.unrelated[0].bucket == BUCKET_UNRELATED


def test_below_floor_is_unrelated_with_evidence():
    """低于阈值但**有部分重合**的，要给出最近的候选与分数，而不是一个空理由。"""
    r = align(
        [{"name": "算法设计与分析"}],
        [{"course_name": "数据分析程序设计", "semester": "2026-2027-1"}],
    )
    assert len(r.unrelated) == 1
    reason = r.unrelated[0].reason
    assert "低于阈值" in reason
    assert "数据分析程序设计" in reason
    assert r.unrelated[0].score > 0.0


def test_zero_overlap_reason_is_accurate():
    """零字符重叠时理由不得说成「课表中没有可比较的课程」——课表里其实有课。"""
    r = align(
        [{"name": "网络数据库系统与开发"}],
        [{"course_name": "马克思主义基本原理", "semester": "2025-2026-2"}],
    )
    assert len(r.unrelated) == 1
    assert "均无字符重叠" in r.unrelated[0].reason


def test_partial_overlap_lands_in_fuzzy_not_unrelated():
    """有实质重合但非子串的，应落「模糊」段引起注意，而不是被归到末尾。

    实测分数：「网络数据库系统与开发」vs「数据库原理」≈ 0.43。
    阈值若定得过高会把这类真有可能对应的课静默归到「不在课表」。
    """
    r = align(
        [{"name": "网络数据库系统与开发"}],
        [{"course_name": "数据库原理", "semester": "2025-2026-2"}],
    )
    assert len(r.fuzzy) == 1, f"期望落入模糊段，实际：{r.unrelated[0].reason if r.unrelated else '?'}"
    assert r.fuzzy[0].bucket == BUCKET_FUZZY


# ═══════════════════════════════════════
# 5. 二次确认与歧义
# ═══════════════════════════════════════

def test_semester_hint_disambiguates_same_name():
    """核心用例：两门高数同名，用课程名后缀的学期锁定本学期那一条。"""
    r = align(
        [
            {"name": "高等数学A1 25-26（1）", "teacher": "陈军刚"},
            {"name": "高等数学A1 24-25（1）", "teacher": "陈军刚"},
        ],
        [{"course_name": "高等数学A1", "teacher": "陈军刚", "semester": "2025-2026-1"}],
    )
    assert [c.chaoxing_name for c in r.confirmed] == ["高等数学A1 25-26（1）"]
    assert "学期" in r.confirmed[0].reason
    # 学期对不上的那条降为模糊，交人工确认
    assert [c.chaoxing_name for c in r.fuzzy] == ["高等数学A1 24-25（1）"]
    assert "无法区分" in r.fuzzy[0].reason or "学期" in r.fuzzy[0].reason


def test_same_name_multi_timetable_without_hint_is_fuzzy():
    r = align(
        [{"name": "数据结构"}],
        [
            {"course_name": "数据结构", "semester": "2025-2026-1"},
            {"course_name": "数据结构", "semester": "2026-2027-1"},
        ],
    )
    assert len(r.confirmed) == 0
    assert len(r.fuzzy) == 1
    assert "跨 2 个学期" in r.fuzzy[0].reason
    assert "需人工确认" in r.fuzzy[0].reason
    assert len(r.fuzzy[0].candidates) == 2


def test_same_name_multi_timetable_hint_locks_one():
    r = align(
        [{"name": "数据结构（2026-2027学年第一学期）"}],
        [
            {"course_name": "数据结构", "semester": "2025-2026-1"},
            {"course_name": "数据结构", "semester": "2026-2027-1"},
        ],
    )
    assert len(r.confirmed) == 1
    assert r.confirmed[0].matched_semester == "2026-2027-1"
    assert "二次确认锁定" in r.confirmed[0].reason


def test_teacher_disambiguates_when_semester_unavailable():
    r = align(
        [{"name": "数据结构", "teacher": "沈教授"}],
        [
            {"course_name": "数据结构", "teacher": "沈教授", "semester": "2025-2026-1"},
            {"course_name": "数据结构", "teacher": "王老师", "semester": "2026-2027-1"},
        ],
    )
    assert len(r.confirmed) == 1
    assert r.confirmed[0].teacher == "沈教授"


def test_single_exact_but_semester_conflict_is_fuzzy():
    """课表里唯一同名，但学期后缀明确对不上 —— 不擅自确认。"""
    r = align(
        [{"name": "高等数学A1 24-25（1）"}],
        [{"course_name": "高等数学A1", "semester": "2025-2026-1"}],
    )
    assert len(r.confirmed) == 0
    assert len(r.fuzzy) == 1


# ═══════════════════════════════════════
# 6. 课表独有（提示条，非勾选对象）
# ═══════════════════════════════════════

def test_timetable_only_reported():
    r = align(
        [{"name": "算法设计与分析"}],
        [
            {"course_name": "算法设计与分析", "semester": "2026-2027-1"},
            {"course_name": "CS原理与分析", "semester": "2025-2026-2"},
            {"course_name": "恋爱观", "semester": "2026-2027-1"},
        ],
    )
    names = {x["name"] for x in r.timetable_only}
    assert names == {"CS原理与分析", "恋爱观"}
    assert all(x["reason"] for x in r.timetable_only)


def test_timetable_only_excludes_fuzzy_matched():
    """模糊匹配上的课表课程也算「已对上」，不该出现在提示条里。"""
    r = align(
        [{"name": "高等数学"}],
        [{"course_name": "高等数学A1", "semester": "2025-2026-1"}],
    )
    assert r.timetable_only == []


# ═══════════════════════════════════════
# 7. 边界与不变式
# ═══════════════════════════════════════

def test_empty_inputs():
    r = align([], [])
    assert r.total_chaoxing == 0
    assert r.timetable_only == []
    assert "基准学期 未指定" in r.summary()


def test_no_silent_drop():
    """不变式：学习通课程总数 == 三段之和（不允许静默丢弃）。"""
    chaoxing = [
        {"name": "算法设计与分析"},
        {"name": "高等数学A1 25-26（1）"},
        {"name": "高等数学A1 24-25（1）"},
        {"name": "恋爱观"},
        {"name": ""},
        {"name": "2025习近平新时代中国特色社会主义思想概论"},
        {"name": "网络数据库系统与开发"},
    ]
    r = align(chaoxing, [
        {"course_name": "算法设计与分析", "semester": "2026-2027-1"},
        {"course_name": "高等数学A1", "semester": "2025-2026-1"},
    ])
    assert r.total_chaoxing == len(chaoxing)
    assert len(r.confirmed) + len(r.fuzzy) + len(r.unrelated) == len(chaoxing)
    for group in (r.confirmed, r.fuzzy, r.unrelated):
        for c in group:
            assert c.reason, f"{c.chaoxing_name} 缺少判定依据"


def test_empty_timetable_means_all_unrelated():
    r = align([{"name": "算法设计与分析"}, {"name": "恋爱观"}], [])
    assert len(r.unrelated) == 2
    assert r.timetable_only == []


def test_to_dict_shape():
    r = align(
        [{"name": "算法设计与分析", "id": "1", "clazz_id": "11"}],
        [{"course_name": "算法设计与分析", "semester": "2026-2027-1"}],
    )
    d = r.to_dict()
    assert set(d) >= {"semester", "counts", "summary", "confirmed", "fuzzy",
                      "unrelated", "timetable_only"}
    assert d["counts"]["confirmed"] == 1
    assert d["confirmed"][0]["name"] == "算法设计与分析"
    assert isinstance(d["confirmed"][0]["candidates"], list)


def test_threshold_constant_sane():
    assert 0 < FUZZY_FLOOR < 1


# ═══════════════════════════════════════
# 8. 一对一占用约束（真实数据发现）
# ═══════════════════════════════════════

def test_confirmed_course_not_reused_as_fuzzy_candidate():
    """已被精确匹配占用的课表课程，不能再给别人当模糊候选。

    真实案例：学习通同时有「机器学习数学基础」（本学期课）与历史课
    「数据可视化设计——机器学习」。后者与前者共享"机器学习"四字，
    相似度 0.42 —— 若不加占用约束，历史课会被误判成"模糊、可能在课表里"。
    """
    r = align(
        [
            {"name": "机器学习数学基础"},
            {"name": "数据可视化设计——机器学习"},
        ],
        [{"course_name": "机器学习数学基础", "semester": "2025-2026-2"}],
    )
    assert [c.chaoxing_name for c in r.confirmed] == ["机器学习数学基础"]
    assert len(r.fuzzy) == 0, "历史课不应被借进来的课表课程拉成模糊"
    assert [c.chaoxing_name for c in r.unrelated] == ["数据可视化设计——机器学习"]
    assert "已被同名课程确认" in r.unrelated[0].reason
    # 理由里要带上被占用的那门课，便于人工复核
    assert "机器学习数学基础" in r.unrelated[0].reason


def test_occupancy_does_not_block_genuine_fuzzy_match():
    """占用约束不能误伤：没被占用的课表课程仍然可以被模糊匹配到。"""
    r = align(
        [
            {"name": "算法设计与分析"},
            {"name": "高等数学"},
        ],
        [
            {"course_name": "算法设计与分析", "semester": "2025-2026-2"},
            {"course_name": "高等数学A1", "semester": "2025-2026-2"},
        ],
    )
    assert len(r.confirmed) == 1
    assert len(r.fuzzy) == 1
    assert r.fuzzy[0].chaoxing_name == "高等数学"
    assert r.fuzzy[0].matched_name == "高等数学A1"


def test_real_semester_hint_confirms_against_real_timetable():
    """真实数据形态：学习通课程名带学期后缀，课表课程名不带 —— 应能确认。

    实测样本：「马克思主义基本原理（2025-2026学年第二学期）」对照课表「马克思主义基本原理」。
    """
    r = align(
        [{"name": "马克思主义基本原理（2025-2026学年第二学期）", "teacher": "瞿霞"}],
        [{"course_name": "马克思主义基本原理", "teacher": "瞿霞",
          "semester": "2025-2026-2"}],
    )
    assert len(r.confirmed) == 1
    assert "学期二次确认一致" in r.confirmed[0].reason


# ═══════════════════════════════════════
# 9. 多时段课程（真实课表发现）
# ═══════════════════════════════════════

def test_multi_slot_same_course_is_not_ambiguity():
    """一门课一周有多个上课时段时，课表里是多条同名记录 —— 那不是歧义。

    真实案例：「机器学习数学基础」周四 1-2 节 + 周五 1-2 节。
    旧实现把它当成"课表中有 2 门同名课程、无法区分"，把一个确定项误降成模糊项。
    """
    r = align(
        [{"name": "机器学习数学基础", "teacher": "符强"}],
        [
            {"course_name": "机器学习数学基础", "teacher": "符强", "semester": "2025-2026-2"},
            {"course_name": "机器学习数学基础", "teacher": "符强", "semester": "2025-2026-2"},
        ],
    )
    assert len(r.confirmed) == 1, f"多时段不应降级为模糊：{[c.chaoxing_name for c in r.fuzzy]}"
    assert "上课时段" in r.confirmed[0].reason
    assert len(r.fuzzy) == 0


def test_cross_semester_same_name_is_ambiguity():
    """跨学期的同名课才是真歧义 —— 必须交人工，且理由要说清跨了几个学期。"""
    r = align(
        [{"name": "高等数学A1"}],
        [
            {"course_name": "高等数学A1", "semester": "2024-2025-1"},
            {"course_name": "高等数学A1", "semester": "2025-2026-1"},
        ],
    )
    assert len(r.fuzzy) == 1
    assert "跨 2 个学期" in r.fuzzy[0].reason
    assert len(r.fuzzy[0].candidates) == 2


def test_timetable_only_dedupes_by_course_name():
    """提示条按课程去重：多时段课程只出现一次，但标注时段数。"""
    r = align(
        [{"name": "算法设计与分析"}],
        [
            {"course_name": "算法设计与分析", "semester": "2025-2026-2"},
            {"course_name": "计算机网络", "semester": "2025-2026-2"},
            {"course_name": "计算机网络", "semester": "2025-2026-2"},
            {"course_name": "计算机网络", "semester": "2025-2026-2"},
            {"course_name": "大学物理实验", "semester": "2025-2026-2"},
        ],
    )
    assert len(r.timetable_only) == 2, r.timetable_only
    by_name = {x["name"]: x for x in r.timetable_only}
    assert by_name["计算机网络"]["slots"] == 3
    assert by_name["大学物理实验"]["slots"] == 1
